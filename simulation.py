"""3D automated warehouse simulator.

Run:  python simulation.py

This program is only the machine: motors, sensors, pallets and vehicles.
It decides nothing. OpenPLC holds all control logic, CODESYS is the operator
panel, and everything here stands still until they are running.

  No OpenPLC program      nothing moves, the amber light on the crane blinks
  OpenPLC running         conveyors and crane follow the PLC outputs
  PLC mode = Auto (2)     forklifts, trucks and robots work too, green light
  PLC alarm               red light

Signals (Modbus holding register = 1024 + MW number)
  simulator -> PLC
    MW0   heartbeat, changes every 0.5 s
    MW1   bit 0 E-stop healthy     1 infeed entry       2 infeed end
              3 outfeed start      4 outfeed exit       5 pallet on the fork
              6 pallet in front of the fork             7 barcode valid
    MW2   barcode (pallet number)
    MW3-5 crane position X, Y, Z in mm
    MW6   bit 0 X fault   1 Y fault   2 Z fault   3 crane is homed
    MW7   bins 1-16 full (bit 0 = bin 1)        MW8   bins 17-24 full
    MW200 pallet number on the crane            MW201-224 in bins 1-24
    MW225 at the end of the infeed (these three are for database.py)
  PLC -> simulator
    MW20  bit 0 infeed motor   1 outfeed motor   2 X on   3 Y on   4 Z on
              5 home the crane                   6 reset the drives
    MW21-23 crane target X, Y, Z in mm
  only read here, for the lights and the window title
    MW42 CODESYS heartbeat   MW60 PLC heartbeat   MW61 mode   MW65 alarms

Mouse: left drag = orbit, right drag = move, wheel = zoom, Home = reset view
Keys:  E  E-stop on/off          J  jam infeed on/off    K  jam outfeed on/off
       F  crane drive fault      L  lose pallet on fork  R  start over
"""
import logging
import math
import random
import threading
import time

from direct.showbase.ShowBase import ShowBase
from panda3d.core import (
    AmbientLight, BitMask32, DirectionalLight, Fog, Geom, GeomNode,
    GeomTriangles, GeomVertexArrayFormat, GeomVertexData, GeomVertexFormat,
    GeomVertexWriter, InternalName, Material, PointLight, Shader, TextNode,
    Vec3, Vec4, WindowProperties, loadPrcFileData,
)
from pymodbus.client import ModbusTcpClient

PLC_HOST, PLC_PORT = "127.0.0.1", 1502
MW = 1024                       # Modbus register of %MW0
logging.getLogger("pymodbus.logging").setLevel(logging.CRITICAL)   # link state is on screen
AUTO = 2                        # value of MW61 when the warehouse is running
MODES = ("Stopped", "Manual", "Auto", "Faulted")
ALARMS = ("E-stop", "simulator lost", "infeed jam", "outfeed jam", "crane timeout",
          "drive fault", "bin conflict", "pallet lost")
PREFILLED_BINS = [2, 3, 5, 8, 9, 12, 14, 17, 19, 22]


# ======================================================================
# 1. THE MACHINE  (no graphics here, all lengths in mm)
# ======================================================================
COLUMNS, LEVELS = 6, 4
COL_PITCH, LEVEL_PITCH = 1000, 800
INFEED = (0, 0)                 # crane X, Y at the pickup station
OUTFEED = (7000, 0)
FORK_OUT, LIFT = 600, 100
BELT_LENGTH, BELT_SPEED, PALLET_GAP = 2000, 550, 900


def bin_xy(bin_no):
    """Crane position of bin 1-24."""
    return (((bin_no - 1) % COLUMNS + 1) * COL_PITCH,
            (bin_no - 1) // COLUMNS * LEVEL_PITCH)


class Axis:
    """A positioning drive: goes to its target while it is enabled."""

    def __init__(self, pos, limit, speed, accel):
        self.pos, self.limit, self.speed, self.accel = pos, limit, speed, accel
        self.vel, self.fault = 0.0, False

    def step(self, target, enabled, dt):
        if not enabled or self.fault:
            self.vel = 0.0
            return
        target = max(0, min(self.limit, target))
        gap = target - self.pos
        want = math.copysign(min(self.speed, math.sqrt(2 * self.accel * abs(gap))), gap)
        change = self.accel * dt * 1.5
        self.vel += max(-change, min(change, want - self.vel))
        new = self.pos + self.vel * dt
        if (target - new) * gap <= 0 or abs(target - new) < 0.5:
            new, self.vel = target, 0.0
        self.pos = new


class Plant:
    """Conveyors, crane, pallets and sensors."""

    def __init__(self):
        self.x = Axis(2600, 7000, 1800, 1600)
        self.y = Axis(900, 2500, 900, 1400)
        self.z = Axis(0, FORK_OUT, 700, 1200)
        self.infeed, self.outfeed = [], []       # [pallet_id, position], front first
        self.bins = {}                           # bin_no -> pallet_id
        self.fork = 0                            # pallet_id on the crane, 0 = empty
        self.homed = self.estop = self.jam_in = self.jam_out = False
        self.crash = ""
        self.beat, self.clock = 0, 0.0
        self.motor_in = self.motor_out = False

    # --- pallets arriving and leaving (done by the forklifts) ---
    def infeed_free(self):
        return not self.infeed or self.infeed[-1][1] >= PALLET_GAP

    def add_pallet(self, pallet_id):
        self.infeed.append([pallet_id, 0.0])

    def pallet_at_exit(self):
        return bool(self.outfeed) and self.outfeed[0][1] >= BELT_LENGTH - 10

    def take_pallet(self):
        return self.outfeed.pop(0)[0]

    # --- what is in front of the crane fork ---
    def spot(self):
        """(name, base height) of the storage place in front of the fork."""
        for name, (x, y) in [("infeed", INFEED), ("outfeed", OUTFEED)] + [
                (n, bin_xy(n)) for n in range(1, COLUMNS * LEVELS + 1)]:
            if abs(self.x.pos - x) <= 10 and y - 10 <= self.y.pos <= y + LIFT + 10:
                return name, y
        return None, 0

    def occupied(self, spot):
        if spot == "infeed":
            return bool(self.infeed) and self.infeed[0][1] >= BELT_LENGTH - 10
        if spot == "outfeed":
            return bool(self.outfeed) and self.outfeed[-1][1] < PALLET_GAP
        return spot in self.bins

    # --- signals ---
    def sensors(self):
        """MW0-MW8"""
        ready = self.occupied("infeed")
        bits = [not self.estop,
                any(p < 400 for _, p in self.infeed),
                ready,
                self.occupied("outfeed"),
                self.pallet_at_exit(),
                self.fork != 0,
                self.occupied(self.spot()[0]),
                ready]
        drive = [self.x.fault, self.y.fault, self.z.fault, self.homed]
        return [self.beat, pack(bits), self.infeed[0][0] if ready else 0,
                round(self.x.pos), round(self.y.pos), round(self.z.pos), pack(drive),
                pack(n in self.bins for n in range(1, 17)),
                pack(n in self.bins for n in range(17, 25))]

    def numbers(self):
        """MW200-MW225"""
        at_end = self.infeed[0][0] if self.occupied("infeed") else 0
        return [self.fork, *(self.bins.get(n, 0) for n in range(1, 25)), at_end]

    def step(self, outputs, dt):
        """outputs = MW20-MW23"""
        self.clock += dt
        self.beat = int(self.clock * 2) % 1000
        word, tx, ty, tz = outputs
        self.motor_in, self.motor_out, ex, ey, ez, home, reset = (
            bool(word >> b & 1) for b in range(7))
        if self.estop or self.crash:
            self.motor_in = self.motor_out = ex = ey = ez = False
        if reset and not self.crash:
            self.x.fault = self.y.fault = self.z.fault = False

        self._belt(self.infeed, self.motor_in and not self.jam_in, dt)
        self._belt(self.outfeed, self.motor_out and not self.jam_out, dt)

        if home and not self.homed:              # fork in first, then X and Y
            fork_in = self.z.pos == 0
            self.z.step(0, ez, dt)
            self.x.step(0, ex and fork_in, dt)
            self.y.step(0, ey and fork_in, dt)
            self.homed = self.x.pos == self.y.pos == self.z.pos == 0
        else:
            y_before = self.y.pos
            self.x.step(tx, ex and self.homed, dt)
            self.y.step(ty, ey and self.homed, dt)
            self.z.step(tz, ez and self.homed, dt)
            self._transfer(y_before)

    @staticmethod
    def _belt(pallets, running, dt):
        if not running:
            return
        stop = BELT_LENGTH
        for p in pallets:
            p[1] = max(p[1], min(stop, p[1] + BELT_SPEED * dt))
            stop = p[1] - PALLET_GAP

    def _transfer(self, y_before):
        """Pick up or put down when the extended fork passes the shelf height."""
        if self.z.pos <= 10 or self.crash:
            return
        spot, base = self.spot()
        middle = base + LIFT / 2
        if spot is None:
            return self._crash("The fork was out while the crane moved")
        if self.occupied(spot) and self.y.pos > middle and (self.fork or y_before > middle):
            return self._crash("The fork hit a stored pallet")
        if self.z.pos < FORK_OUT - 5:
            if (y_before - middle) * (self.y.pos - middle) < 0:
                self._crash("Lifted before the fork was fully out")
            return
        if y_before <= middle < self.y.pos and self.occupied(spot):
            self.fork = (self.infeed.pop(0)[0] if spot == "infeed" else
                         self.outfeed.pop()[0] if spot == "outfeed" else
                         self.bins.pop(spot))
        elif self.y.pos <= middle < y_before and self.fork:
            if spot == "infeed":
                self.infeed.insert(0, [self.fork, float(BELT_LENGTH)])
            elif spot == "outfeed":
                self.outfeed.append([self.fork, 0.0])
            else:
                self.bins[spot] = self.fork
            self.fork = 0

    def _crash(self, why):
        self.crash = why
        self.x.fault = self.y.fault = self.z.fault = True


def pack(bits):
    return sum(1 << i for i, b in enumerate(bits) if b)


# ======================================================================
# 2. PLC LINK  (Modbus TCP, runs in the background)
# ======================================================================
class PlcLink(threading.Thread):
    """Sensors are only written while the warehouse program is running in the
    PLC. If the program or the connection stops, the machine stops."""

    def __init__(self, host=PLC_HOST, port=PLC_PORT):
        super().__init__(daemon=True)
        self.client = ModbusTcpClient(host, port=port, timeout=1, retries=0)
        self.connected = self.plc_alive = self.hmi_alive = False
        self.mode = self.alarms = 0
        self.outputs = [0, 0, 0, 0]              # MW20-MW23
        self.sensors = None                      # MW0-MW8, nothing to send before the scene is ready
        self.numbers = []                        # MW200-MW225

    @property
    def ready(self):
        """The program runs and has noticed us (alarm bit 1 = simulator lost)."""
        return self.plc_alive and not self.alarms & 2

    def run(self):
        seen = {}                                # word -> (last value, time it changed)
        while True:
            try:
                if not self.client.connected and not self.client.connect():
                    raise ConnectionError
                r = self.client.read_holding_registers(MW + 20, count=46)
                if r.isError():
                    raise ConnectionError
                word = dict(enumerate(r.registers, 20))
                self.connected = True
                self.hmi_alive = self._counting(seen, 42, word[42])
                self.mode, self.alarms = word[61], word[65]
                self.outputs = r.registers[:4]
                self.plc_alive = self._counting(seen, 60, word[60])
                if self.plc_alive and self.sensors:
                    if (self.client.write_registers(MW, self.sensors).isError()
                            or self.client.write_registers(MW + 200, self.numbers).isError()):
                        raise ConnectionError
                time.sleep(0.03)
            except Exception:                    # link lost: everything stops, try again
                self.connected = self.plc_alive = self.hmi_alive = False
                seen.clear()
                self.client.close()
                time.sleep(1)

    @staticmethod
    def _counting(seen, number, value):
        """True while a heartbeat keeps changing."""
        now = time.monotonic()
        old, changed = seen.get(number, (value, -10.0))
        if value != old:
            changed = now
        seen[number] = (value, changed)
        return now - changed < 1.5


# ======================================================================
# 3. 3D BUILDING BLOCKS  (1 unit = 1 metre, x right, y back, z up)
# ======================================================================
DECK = 0.5                      # height of level 1 and the conveyors
SHADOW = BitMask32.bit(5)       # things hidden from this make no shadow
RACK_Y = 0.6                    # middle of the rack, the crane runs at y = 0

STEEL, ORANGE, WHITE, DARK = "#2C4C78", "#E9602F", "#ECEBE8", "#22222B"
NAVY, WOOD, YELLOW, CRATE = "#20245E", "#C2925A", "#F2B632", "#1E2740"
CARGO = ["#3E6191", "#5B7FAE", "#8FA9C6", "#E4E6E8", "#D3D7DB", "#B98658", "#E9602F"]


def rgb(hex_colour, k=1.0):
    """Screen colour to the linear light values the renderer needs."""
    v = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    return Vec4(*[k * (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
                  for c in v], 1)


def _vertex_format():
    a = GeomVertexArrayFormat()
    a.addColumn(InternalName.getVertex(), 3, Geom.NTFloat32, Geom.CPoint)
    a.addColumn(InternalName.getNormal(), 3, Geom.NTFloat32, Geom.CNormal)
    a.addColumn(InternalName.getTangent(), 4, Geom.NTFloat32, Geom.CVector)
    a.addColumn(InternalName.getColor(), 4, Geom.NTFloat32, Geom.CColor)
    f = GeomVertexFormat()
    f.addArray(a)
    return GeomVertexFormat.registerFormat(f)


FORMAT = _vertex_format()


class Mesh:
    """Collects many simple shapes into one fast 3D object."""

    def __init__(self):
        self.verts, self.faces = [], []

    def face(self, points, normal, colour):
        n = len(self.verts)
        tangent = (points[1] - points[0]).normalized()
        self.verts += [(p, normal, tangent, colour) for p in points]
        self.faces += [(n, n + i, n + i + 1) for i in range(1, len(points) - 1)]

    def _block(self, c, u, v, w, colour):
        for a, b, d in ((u, v, w), (v, w, u), (w, u, v)):
            for s in (1, -1):
                q = [c + d * s + a * i * s + b * j
                     for i, j in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
                self.face(q, (d * s).normalized(), colour)

    def box(self, x, y, z, sx, sy, sz, colour, turn=0):
        """Box with its centre at x, y and its bottom at z."""
        a = math.radians(turn)
        self._block(Vec3(x, y, z + sz / 2),
                    Vec3(math.cos(a), math.sin(a), 0) * (sx / 2),
                    Vec3(-math.sin(a), math.cos(a), 0) * (sy / 2),
                    Vec3(0, 0, sz / 2), rgb(colour))
        return self

    def beam(self, p, q, width, colour):
        """Square bar between two points."""
        p, q = Vec3(*p), Vec3(*q)
        d = q - p
        side = d.cross(Vec3(0, 0, 1) if abs(d.normalized().z) < 0.9 else Vec3(1, 0, 0))
        side.normalize()
        up = side.cross(d).normalized()
        self._block((p + q) / 2, side * (width / 2), up * (width / 2), d / 2, rgb(colour))
        return self

    def tube(self, p, q, r, colour, r2=None, sides=20):
        """Round bar or cone between two points."""
        p, q, r2, c = Vec3(*p), Vec3(*q), r if r2 is None else r2, rgb(colour)
        d = (q - p).normalized()
        u = d.cross(Vec3(0, 0, 1) if abs(d.z) < 0.9 else Vec3(1, 0, 0)).normalized()
        v = d.cross(u)
        ring = [u * math.cos(2 * math.pi * i / sides) + v * math.sin(2 * math.pi * i / sides)
                for i in range(sides + 1)]
        for a, b in zip(ring, ring[1:]):
            n = len(self.verts)
            self.verts += [(p + a * r, a, d, c), (p + b * r, b, d, c),
                           (q + b * r2, b, d, c), (q + a * r2, a, d, c)]
            self.faces += [(n, n + 1, n + 2), (n, n + 2, n + 3)]
        self.face([p + a * r for a in reversed(ring[:-1])], -d, c)
        self.face([q + a * r2 for a in ring[:-1]], d, c)
        return self

    def build(self, parent, rough=0.6, metal=0.0, glow=None):
        data = GeomVertexData("mesh", FORMAT, Geom.UHStatic)
        data.setNumRows(len(self.verts))
        out = [GeomVertexWriter(data, n) for n in ("vertex", "normal", "tangent", "color")]
        for p, n, t, c in self.verts:
            out[0].addData3(p)
            out[1].addData3(n)
            out[2].addData4(t.x, t.y, t.z, 1)
            out[3].addData4(c)
        tris = GeomTriangles(Geom.UHStatic)
        for f in self.faces:
            tris.addVertices(*f)
        geom = Geom(data)
        geom.addPrimitive(tris)
        node = GeomNode("mesh")
        node.addGeom(geom)
        np = parent.attachNewNode(node)
        m = Material()
        m.setBaseColor((1, 1, 1, 1))
        m.setRoughness(rough)
        m.setMetallic(metal)
        m.setEmission(rgb(*glow) if glow else (0, 0, 0, 1))
        np.setMaterial(m)
        np.setTwoSided(False)
        return np


def add_pallet(mesh, x, y, z, seed, long=0.8, deep=0.6, tall=0.52):
    """Wooden pallet with boxes on it."""
    rnd = random.Random(seed)
    for dy in (-0.42, 0, 0.42):
        mesh.box(x, y + dy * deep, z, long, 0.07, 0.07, WOOD)
    for i in range(5):
        mesh.box(x + (i - 2) * long * 0.21, y, z + 0.07, long * 0.16, deep, 0.025, WOOD)
    top, colour = z + 0.095, rnd.choice(CARGO)
    nx, rows = rnd.choice(((2, 2), (2, 2), (3, 2), (1, 1)))
    for i in range(nx):
        for j in range(2):
            for k in range(rows):
                if k == rows - 1 and rows > 1 and rnd.random() < 0.15:
                    continue
                w, d, h = long * 0.94 / nx, deep * 0.47, (tall - 0.1) / rows
                c = colour if rnd.random() < 0.75 else rnd.choice(CARGO)
                bx, by, bz = x + (i - (nx - 1) / 2) * w, y + (j - 0.5) * d, top + k * h
                mesh.box(bx, by, bz, w * 0.97, d * 0.97, h * 0.97, c)
                if j == 0:                       # white label on the front
                    mesh.box(bx + w * 0.2, by - d * 0.487, bz + h * 0.45,
                             w * 0.3, 0.004, h * 0.28, "#F6F6F4")


def add_crate(mesh, x, y, z):
    """Dark open plastic crate on a pallet."""
    for i in (-1, 0, 1):
        mesh.box(x, y + i * 0.3, z, 0.95, 0.09, 0.1, WOOD)
    mesh.box(x, y, z + 0.1, 0.92, 0.72, 0.04, CRATE)
    for k in range(4):
        h = z + 0.14 + k * 0.11
        for s in (-1, 1):
            mesh.box(x, y + s * 0.35, h, 0.92, 0.03, 0.07, CRATE)
            mesh.box(x + s * 0.45, y, h, 0.03, 0.72, 0.07, CRATE)
    for sx in (-1, 1):
        for sy in (-1, 1):
            mesh.box(x + sx * 0.44, y + sy * 0.34, z + 0.1, 0.05, 0.05, 0.47, CRATE)


# ======================================================================
# 4. MOVING VEHICLES AND ROBOTS
# ======================================================================
def curve(p, q, reverse=False):
    """Smooth driving path between two poses (x, y, heading in degrees)."""
    flip = -1 if reverse else 1
    size = math.dist(p[:2], q[:2]) * 1.15
    t0, t1 = [(math.cos(math.radians(a)) * size * flip, math.sin(math.radians(a)) * size * flip)
              for a in (p[2], q[2])]
    points = []
    for i in range(61):
        t = i / 60
        a, b, c, d = 2*t**3 - 3*t**2 + 1, t**3 - 2*t**2 + t, -2*t**3 + 3*t**2, t**3 - t**2
        points.append([a * p[k] + b * t0[k] + c * q[k] + d * t1[k] for k in (0, 1)])
    path, run = [], 0.0
    for i, pt in enumerate(points):
        a, b = points[max(0, i - 1)], points[min(60, i + 1)]
        if i:
            run += math.dist(points[i - 1], pt)
        path.append((run, pt[0], pt[1],
                     math.degrees(math.atan2((b[1] - a[1]) * flip, (b[0] - a[0]) * flip))))
    path[0], path[-1] = (0.0, *p), (run, *q)
    return path


def ease(t):
    return t * t * (3 - 2 * t)


def turn_between(a, b, t):
    return a + ((b - a + 180) % 360 - 180) * t


class Truck:
    """Trailer with a moving floor. Its open end faces the warehouse."""
    SLOTS = 6

    def __init__(self, app, x, y, heading, loaded):
        self.app, self.dock_x, self.loaded = app, x, loaded
        self.away = -1 if heading == 0 else 1
        self.node = app.render.attachNewNode("truck")
        self.node.setPosHpr(x, y, 0, heading, 0, 0)
        self.cargo, self.offset, self.docked = [], 0 if loaded else 1, True
        m = Mesh()
        m.box(-3.1, 0, 0.66, 6.2, 1.5, 0.2, "#3A3C48")
        m.box(-6.15, 0, 0.86, 0.08, 1.5, 1.6, WHITE)
        m.box(-3.1, 0, 2.42, 6.2, 1.5, 0.06, WHITE)
        for sx in (0, -1.55, -3.1, -4.65, -6.15):
            for sy in (-0.72, 0.72):
                m.box(sx - 0.03, sy, 0.86, 0.06, 0.05, 1.58, WHITE)
        for sy in (-0.74, 0.74):
            m.box(-3.1, sy, 0.86, 6.2, 0.03, 0.3, NAVY)
            m.box(-3.1, sy, 1.12, 6.2, 0.035, 0.05, ORANGE)
        m.box(-7.35, 0, 0.55, 1.5, 1.45, 1.75, NAVY)             # cab
        m.box(-7.35, 0, 0.55, 1.54, 1.49, 0.16, ORANGE)
        m.box(-8.09, 0, 1.45, 0.06, 1.25, 0.6, "#101018")
        for sy in (-0.73, 0.73):
            m.box(-7.55, sy, 1.45, 0.75, 0.03, 0.55, "#101018")
        for wx in (-0.9, -1.75, -5.6, -7.6):
            for sy in (-0.62, 0.62):
                m.tube((wx, sy - 0.12, 0.38), (wx, sy + 0.12, 0.38), 0.38, "#15151A")
                m.tube((wx, sy - 0.125, 0.38), (wx, sy + 0.125, 0.38), 0.18, "#8D9097")
        m.build(self.node, rough=0.45)
        Mesh().box(-8.13, -0.5, 0.8, 0.03, 0.22, 0.14, WHITE).box(
            -8.13, 0.5, 0.8, 0.03, 0.22, 0.14, WHITE).build(self.node, glow=("#FFE2B0", 5))
        if loaded:
            self.fill()
        self.program = self._run()

    def fill(self):
        for _ in range(self.SLOTS):
            pallet = self.app.new_pallet()
            pallet.reparentTo(self.node)
            pallet.setPosHpr(self.slot(len(self.cargo)), 0, 0.88, 0, 0, 0)
            self.cargo.append(pallet)

    @staticmethod
    def slot(i):
        return -0.5 - i * 0.95

    def step(self, dt):
        self.dt = dt
        next(self.program)
        for i, pallet in enumerate(self.cargo):
            x = pallet.getX()
            gap = self.slot(i + self.offset) - x
            pallet.setX(x + max(-0.6 * dt, min(0.6 * dt, gap)))

    def _drive(self, start, end, seconds):
        t = 0.0
        while t < 1:
            t = min(1, t + self.dt / seconds)
            # pull away slowly, dock slowly
            k = t ** 2.2 if abs(end) > abs(start) else 1 - (1 - t) ** 2.2
            self.node.setX(self.dock_x + self.away * (start + (end - start) * k))
            yield

    def _run(self):
        while True:
            while (self.cargo if self.loaded else len(self.cargo) < self.SLOTS):
                yield
            self.docked = False
            wait = 5.0
            while wait > 0:                      # let the forklift back out
                wait -= self.dt
                yield
            yield from self._drive(0, 60, 9)
            for pallet in self.cargo:
                pallet.removeNode()
            self.cargo = []
            if self.loaded:
                self.fill()
            yield from self._drive(60, 0, 9)
            self.docked = True


class Forklift:
    """Left one unloads the truck, right one loads it (mirrored path)."""
    TRUCK, TURN_LOW, BELT, TURN_HIGH = (
        (-8.25, -3, 180), (-6.3, -4.9, 90), (-3.15, RACK_Y, 0), (-5.5, 2.7, -90))

    def __init__(self, app, truck, unloading):
        self.app, self.truck, self.plant = app, truck, app.plant
        poses = [self.TRUCK, self.TURN_LOW, self.BELT, self.TURN_HIGH]
        if not unloading:
            poses = [(7 - x, y, 180 - h) for x, y, h in poses]
        self.at_truck, self.low, self.at_belt, self.high = poses
        self.node = app.render.attachNewNode("forklift")
        self.place(self.high if unloading else self.low)
        self._model()
        self.lift = 0.12
        self.forks.setZ(self.lift)
        self.load = None
        self.program = self._unload() if unloading else self._ship()

    def _model(self):
        m = Mesh()
        m.box(-0.35, 0, 0.16, 1.15, 0.78, 0.42, ORANGE)
        m.box(-0.78, 0, 0.3, 0.36, 0.74, 0.55, ORANGE)
        m.box(-0.35, 0, 0.12, 1.2, 0.8, 0.1, DARK)
        m.box(-0.42, 0, 0.58, 0.42, 0.46, 0.1, DARK)             # seat
        m.box(-0.62, 0, 0.62, 0.1, 0.44, 0.45, DARK)
        m.beam((0.08, 0, 0.55), (-0.08, 0, 0.98), 0.05, DARK)    # steering
        m.tube((-0.1, 0, 0.98), (-0.13, 0, 1.0), 0.14, DARK)
        for sy in (-0.34, 0.34):                                 # overhead guard
            m.beam((-0.85, sy, 0.8), (-0.68, sy, 1.72), 0.05, DARK)
            m.beam((0.18, sy, 0.55), (0.02, sy, 1.72), 0.05, DARK)
            m.beam((-0.7, sy, 1.72), (0.04, sy, 1.72), 0.05, DARK)
        for i in range(6):
            m.beam((-0.66 + i * 0.135, -0.34, 1.73), (-0.66 + i * 0.135, 0.34, 1.73), 0.03, DARK)
        for sy in (-0.24, 0.24):                                 # mast
            m.box(0.42, sy, 0.1, 0.1, 0.07, 2.0, DARK)
        m.box(0.42, 0, 2.05, 0.1, 0.55, 0.06, DARK)
        for wx, r in ((0.2, 0.2), (-0.72, 0.17)):
            for sy in (-0.36, 0.36):
                m.tube((wx, sy - 0.07, r), (wx, sy + 0.07, r), r, "#17171C")
                m.tube((wx, sy - 0.075, r), (wx, sy + 0.075, r), r * 0.5, "#C9CBD0")
        m.build(self.node, rough=0.4)
        Mesh().tube((-0.6, 0.2, 1.75), (-0.6, 0.2, 1.87), 0.05, YELLOW).build(
            self.node, glow=("#FF9A1F", 4))
        self.forks = self.node.attachNewNode("forks")
        f = Mesh().box(0.52, 0, 0, 0.05, 0.6, 0.42, "#3A3D45")
        for sy in (-0.18, 0.18):
            f.box(1.05, sy, 0, 1.05, 0.1, 0.035, "#3A3D45")
        f.build(self.forks, rough=0.35, metal=0.6)

    def place(self, pose):
        self.node.setPosHpr(pose[0], pose[1], 0, pose[2], 0, 0)

    def step(self, dt):
        self.dt = dt
        next(self.program)
        self.forks.setZ(self.lift)

    def _drive(self, start, end, reverse=False, speed=1.9):
        path = curve(start, end, reverse)
        total, t, i = path[-1][0], 0.0, 0
        while t < 1:
            t = min(1, t + self.dt * speed / total)
            run = ease(t) * total
            while i < len(path) - 2 and path[i + 1][0] < run:
                i += 1
            a, b = path[i], path[i + 1]
            k = (run - a[0]) / max(1e-6, b[0] - a[0])
            self.place((a[1] + (b[1] - a[1]) * k, a[2] + (b[2] - a[2]) * k,
                        turn_between(a[3], b[3], k)))
            yield

    def _lift_to(self, height, speed=0.45):
        while self.lift != height:
            gap = height - self.lift
            self.lift = height if abs(gap) < speed * self.dt else (
                self.lift + math.copysign(speed * self.dt, gap))
            yield

    def _hold(self, pallet):
        pallet.wrtReparentTo(self.forks)
        pallet.setPosHpr(1.15, 0, 0.0, 0, 0, 0)
        self.load = pallet

    def _unload(self):
        t, p = self.truck, self.plant
        while True:
            while not (t.docked and t.cargo):
                yield
            yield from self._lift_to(0.88)
            yield from self._drive(self.high, self.at_truck)
            while abs(t.cargo[0].getX() - t.slot(0)) > 0.01:
                yield
            self._hold(t.cargo.pop(0))
            yield from self._lift_to(1.0)
            yield from self._drive(self.at_truck, self.low, reverse=True)
            yield from self._lift_to(0.62)
            while not p.infeed_free():
                yield
            yield from self._drive(self.low, self.at_belt)
            yield from self._lift_to(DECK)
            p.add_pallet(self.load.getPythonTag("id"))
            self.load.reparentTo(self.app.render)
            self.load = None
            yield from self._drive(self.at_belt, self.high, reverse=True)

    def _ship(self):
        t, p = self.truck, self.plant
        while True:
            yield from self._lift_to(DECK)
            while not (p.pallet_at_exit() and t.docked):
                yield
            yield from self._drive(self.low, self.at_belt)
            self._hold(self.app.pallets[p.take_pallet()])
            yield from self._lift_to(0.62)
            yield from self._drive(self.at_belt, self.high, reverse=True)
            yield from self._lift_to(1.0)
            yield from self._drive(self.high, self.at_truck)
            yield from self._lift_to(0.88)
            self.load.reparentTo(t.node)
            self.load.setPosHpr(t.slot(0), 0, 0.88, 0, 0, 0)
            t.offset = 0
            t.cargo.insert(0, self.load)
            self.load = None
            yield from self._drive(self.at_truck, self.low, reverse=True)
            t.offset = 1


class RobotArm:
    """White picking robot that moves parts between two crates."""
    L1, L2, SHOULDER, TOOL = 0.72, 0.66, 0.72, 0.24

    def __init__(self, app, x, y, delay):
        self.app, self.x, self.y = app, x, y
        root = app.render.attachNewNode("robot")
        root.setPos(x, y, 0)
        Mesh().box(0, 0, 0.06, 0.8, 0.62, 0.2, DARK).tube(
            (0, 0, 0.26), (0, 0, 0.42), 0.27, WHITE, 0.2).build(root, rough=0.35)
        self.turret = root.attachNewNode("turret")
        Mesh().tube((0, 0, 0.42), (0, 0, 0.78), 0.17, WHITE, 0.14).tube(
            (-0.17, 0, self.SHOULDER), (0.17, 0, self.SHOULDER), 0.14, WHITE).build(
            self.turret, rough=0.3)
        self.arm1 = self.turret.attachNewNode("arm1")
        self.arm1.setZ(self.SHOULDER)
        Mesh().tube((0, 0, 0), (0, self.L1, 0), 0.11, WHITE, 0.085).tube(
            (-0.13, self.L1, 0), (0.13, self.L1, 0), 0.105, DARK).build(self.arm1, rough=0.3)
        self.arm2 = self.arm1.attachNewNode("arm2")
        self.arm2.setY(self.L1)
        Mesh().tube((0, 0, 0), (0, self.L2, 0), 0.085, WHITE, 0.06).tube(
            (-0.09, self.L2, 0), (0.09, self.L2, 0), 0.07, DARK).build(self.arm2, rough=0.3)
        self.wrist = self.arm2.attachNewNode("wrist")
        self.wrist.setY(self.L2)
        Mesh().tube((0, 0, 0), (0, self.TOOL - 0.05, 0), 0.05, WHITE).box(
            0, self.TOOL - 0.04, -0.07, 0.2, 0.04, 0.14, DARK).build(self.wrist, rough=0.35)

        crates = Mesh()
        self.spots = [[], []]
        for side, dx in enumerate((-1.05, 1.05)):
            add_crate(crates, x + dx, y - 0.1, 0)
            for i in range(6):
                self.spots[side].append(
                    Vec3(x + dx + (i % 3 - 1) * 0.27, y - 0.1 + (i // 3 - 0.5) * 0.3, 0.14))
        crates.build(app.render, rough=0.7)
        self.parts = []
        for i, p in enumerate(self.spots[0]):
            part = Mesh().box(0, 0, 0, 0.2, 0.2, 0.34, CARGO[i % 4]).box(
                0, 0, 0.34, 0.08, 0.08, 0.05, ORANGE).build(app.render)
            part.setPos(p)
            self.parts.append(part)
        self.tip = Vec3(0, -0.7, 1.2)            # relative to the robot base
        self.wait = delay
        self.program = self._run()
        self._pose()

    def _pose(self):
        r = math.hypot(self.tip.x, self.tip.y)
        h = self.tip.z + self.TOOL - self.SHOULDER
        d = min(math.hypot(r, h), self.L1 + self.L2 - 0.001)
        elbow = math.acos(max(-1, min(1, (d*d - self.L1**2 - self.L2**2) / (2*self.L1*self.L2))))
        lift = math.atan2(h, r) + math.acos(
            max(-1, min(1, (self.L1**2 + d*d - self.L2**2) / (2 * self.L1 * d))))
        self.turret.setH(math.degrees(math.atan2(-self.tip.x, self.tip.y)))
        self.arm1.setP(math.degrees(lift))
        self.arm2.setP(-math.degrees(elbow))
        self.wrist.setP(-90 - math.degrees(lift - elbow))

    def step(self, dt):
        self.dt = dt
        next(self.program)

    def _pause(self, seconds):
        while seconds > 0:
            seconds -= self.dt
            yield

    def _swing(self, goal, seconds, part=None):
        """Turn around the base instead of cutting through it."""
        a, b = self.tip, goal
        a0, a1 = math.atan2(a.y, a.x), math.atan2(b.y, b.x)
        a0, a1 = [v - 2 * math.pi if v > math.pi / 2 else v for v in (a0, a1)]
        r0, r1, t = math.hypot(a.x, a.y), math.hypot(b.x, b.y), 0.0
        while t < 1:
            t = min(1, t + self.dt / seconds)
            k = ease(t)
            ang, r = a0 + (a1 - a0) * k, r0 + (r1 - r0) * k
            self.tip = Vec3(r * math.cos(ang), r * math.sin(ang), a.z + (b.z - a.z) * k)
            self._pose()
            if part:
                part.setPos(self.x + self.tip.x, self.y + self.tip.y, self.tip.z - 0.39)
            yield

    def _run(self):
        yield from self._pause(self.wait)
        side = 0
        while True:
            for i, part in enumerate(self.parts):
                base = Vec3(self.x, self.y, 0)
                pick, drop = self.spots[side][i] - base, self.spots[1 - side][i] - base
                up, grip = Vec3(0, 0, 1.15), Vec3(0, 0, 0.39)
                yield from self._swing(pick + up, 0.9)
                yield from self._swing(pick + grip, 0.6)
                yield from self._pause(0.2)
                yield from self._swing(pick + up, 0.6, part)
                yield from self._swing(drop + up, 1.3, part)
                yield from self._swing(drop + grip, 0.6, part)
                yield from self._pause(0.2)
                yield from self._swing(drop + up, 0.6)
            side = 1 - side
            yield from self._pause(1.5)


class CrateRobot:
    """Low mobile robot that carries crates around the taped lane."""
    X0, X1, Y0, Y1, R = -2.6, 9.6, -7.0, -4.3, 0.9
    LX, LY, ARC = X1 - X0 - 2 * R, Y1 - Y0 - 2 * R, math.pi / 2 * R
    LENGTH = 2 * (LX + LY + 2 * ARC)

    def __init__(self, app, start):
        self.s = start
        self.node = app.render.attachNewNode("amr")
        m = Mesh().box(0, 0, 0.07, 1.1, 0.8, 0.2, WHITE).box(0, 0, 0.05, 1.14, 0.84, 0.09, DARK)
        m.box(0, 0, 0.27, 0.95, 0.7, 0.03, DARK)
        for sx in (-0.35, 0.35):
            for sy in (-0.36, 0.36):
                m.tube((sx, sy - 0.05, 0.09), (sx, sy + 0.05, 0.09), 0.09, "#15151A")
        add_crate(m, 0, 0, 0.3)
        m.build(self.node, rough=0.45)
        Mesh().box(0.572, 0, 0.12, 0.01, 0.6, 0.04, WHITE).build(self.node, glow=("#7FD6FF", 4))
        self.step(0)                             # stand in the lane from the start

    @classmethod
    def at(cls, s):
        """Position and heading on the rounded rectangle, counter-clockwise."""
        s %= cls.LENGTH
        x, y, h = cls.X0 + cls.R, cls.Y0, 0.0
        for straight in (cls.LX, cls.LY, cls.LX, cls.LY):
            a = math.radians(h)
            if s <= straight:
                return x + math.cos(a) * s, y + math.sin(a) * s, h
            x, y, s = x + math.cos(a) * straight, y + math.sin(a) * straight, s - straight
            if s <= cls.ARC:
                t = s / cls.R
                return (x + cls.R * (math.cos(a) * math.sin(t) - math.sin(a) * (1 - math.cos(t))),
                        y + cls.R * (math.sin(a) * math.sin(t) + math.cos(a) * (1 - math.cos(t))),
                        h + math.degrees(t))
            x += cls.R * (math.cos(a) - math.sin(a))
            y += cls.R * (math.sin(a) + math.cos(a))
            s, h = s - cls.ARC, h + 90
        return x, y, h

    def step(self, dt):
        self.s += 1.1 * dt
        x, y, h = self.at(self.s)
        self.node.setPosHpr(x, y, 0, h, 0, 0)


# ======================================================================
# 5. THE SCENE
# ======================================================================
SKY_VERT = """#version 120
uniform mat4 p3d_ModelViewProjectionMatrix;
attribute vec4 p3d_Vertex;
varying vec3 dir;
void main() { dir = p3d_Vertex.xyz; gl_Position = p3d_ModelViewProjectionMatrix * p3d_Vertex; }
"""
SKY_FRAG = """#version 120
varying vec3 dir;
uniform float drift;
float hash(vec2 p) { return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453); }
float noise(vec2 p) {
    vec2 i = floor(p), f = fract(p);
    f = f * f * (3.0 - 2.0 * f);
    return mix(mix(hash(i), hash(i + vec2(1, 0)), f.x),
               mix(hash(i + vec2(0, 1)), hash(i + vec2(1, 1)), f.x), f.y);
}
float clouds(vec2 p) {
    float v = 0.0, a = 0.5;
    for (int i = 0; i < 5; i++) { v += a * noise(p); p = p * 2.03 + 17.0; a *= 0.5; }
    return v;
}
void main() {
    vec3 d = normalize(dir);
    float h = d.z;
    vec3 glow = vec3(0.60, 0.175, 0.065), pink = vec3(0.36, 0.125, 0.095), top = vec3(0.15, 0.075, 0.105);
    vec3 col = mix(glow, pink, smoothstep(0.0, 0.22, h));
    col = mix(col, top, smoothstep(0.18, 0.75, h));
    if (h > 0.01) {
        vec2 p = d.xy / (h + 0.16);
        float c = clouds(p * vec2(0.9, 1.7) + vec2(drift, 0.0));
        float m = smoothstep(0.46, 0.75, c) * smoothstep(0.01, 0.12, h);
        col = mix(col, vec3(0.66, 0.27, 0.17), m * 0.75);
    }
    col = mix(vec3(0.12, 0.042, 0.035), col, smoothstep(-0.03, 0.03, h));
    gl_FragColor = vec4(col, 1.0);
}
"""


class Simulator(ShowBase):
    def __init__(self, link, offscreen=False):
        loadPrcFileData("", "window-title Automated warehouse\nwin-size 1600 900\n"
                            "dpi-aware true\nsync-video true\ntext-pixels-per-unit 90\n"
                            "text-minfilter linear_mipmap_linear\nframebuffer-srgb false")
        super().__init__(windowType="offscreen" if offscreen else None)
        import simplepbr
        simplepbr.init(msaa_samples=8, max_lights=6, enable_shadows=True, shadow_bias=0.004,
                       use_normal_maps=False, use_emission_maps=True, enable_fog=True,
                       exposure=1.0)
        self.disableMouse()
        self.font_head = self._font("seguisb.ttf")

        self.link, self.status = link, ""
        self._lights()
        self._site()
        self._background_racks()
        self._live_rack()
        self._conveyors()
        self._crane()
        self.vehicles = []
        self.start()
        self._camera()
        self.taskMgr.add(self._frame, "frame")

    def _font(self, name):
        font = self.loader.loadFont("/c/Windows/Fonts/" + name, okMissing=True)
        return font if font and font.isValid() else TextNode.getDefaultFont()

    # --- start and reset ---
    def start(self):
        for v in self.vehicles:
            v.node.removeNode()
        for p in getattr(self, "pallets", {}).values():
            if not p.isEmpty():
                p.removeNode()
        self.pallets, self.next_id, self.leftover = {}, 1001, 0.0
        self.plant = Plant()
        for b in PREFILLED_BINS:
            self.plant.bins[b] = self.new_pallet().getPythonTag("id")
        self.link.numbers = self.plant.numbers()
        self.link.sensors = self.plant.sensors()
        inbound = Truck(self, -8.9, -3, 0, loaded=True)
        outbound = Truck(self, 15.9, -3, 180, loaded=False)
        self.vehicles = [inbound, outbound, Forklift(self, inbound, True),
                         Forklift(self, outbound, False),
                         CrateRobot(self, 0), CrateRobot(self, 14)]
        if not hasattr(self, "robots"):
            self.robots = [RobotArm(self, 0.9, -2.5, 0), RobotArm(self, 6.1, -2.5, 1.7)]

    def new_pallet(self):
        node = self.render.attachNewNode("pallet")
        m = Mesh()
        add_pallet(m, 0, 0, 0, self.next_id)
        m.build(node, rough=0.75)
        node.setPythonTag("id", self.next_id)
        self.pallets[self.next_id] = node
        self.next_id += 1
        return node

    # --- lights, sky, building ---
    def _lights(self):
        sun = DirectionalLight("sun")
        sun.setColor(rgb("#FFCB9C", 3.3))
        sun.setShadowCaster(True, 4096, 4096)
        sun.getLens().setFilmSize(52, 36)
        sun.setCameraMask(SHADOW)
        sun.getLens().setNearFar(5, 90)
        n = self.render.attachNewNode(sun)
        n.setPos(-22, -30, 25)
        n.lookAt(3.5, 0, 0)
        self.render.setLight(n)
        fill = DirectionalLight("fill")
        fill.setColor(rgb("#7F93D0", 0.55))
        n = self.render.attachNewNode(fill)
        n.setHpr(-140, -35, 0)
        self.render.setLight(n)
        for x in (-3, 3.5, 10):
            p = PointLight("lamp")
            p.setColor(rgb("#FFF0DC", 12))
            p.setAttenuation((1, 0, 0.55))
            n = self.render.attachNewNode(p)
            n.setPos(x, 1.0, 7.2)
            self.render.setLight(n)
        ambient = AmbientLight("ambient")
        ambient.setColor(rgb("#8F9CC4", 0.20))
        self.render.setLight(self.render.attachNewNode(ambient))
        fog = Fog("haze")
        fog.setColor(0.26, 0.085, 0.055)
        fog.setExpDensity(0.0022)
        self.render.setFog(fog)

        dome = Mesh()
        steps = [(math.sin(math.radians(a)), math.cos(math.radians(a))) for a in range(-90, 91, 6)]
        for (z0, r0), (z1, r1) in zip(steps, steps[1:]):
            for k in range(48):
                a, b = math.radians(k * 7.5), math.radians(k * 7.5 + 7.5)
                dome.face([Vec3(r0 * math.cos(b), r0 * math.sin(b), z0),
                           Vec3(r0 * math.cos(a), r0 * math.sin(a), z0),
                           Vec3(r1 * math.cos(a), r1 * math.sin(a), z1),
                           Vec3(r1 * math.cos(b), r1 * math.sin(b), z1)], Vec3(0, 0, 1), Vec4(1))
        self.sky = dome.build(self.render)
        self.sky.setScale(400)
        self.sky.setTwoSided(True)
        self.sky.setShader(Shader.make(Shader.SL_GLSL, SKY_VERT, SKY_FRAG), 10)
        self.sky.setShaderInput("drift", 0.0)
        self.sky.setBin("background", 0)
        self.sky.setDepthWrite(False)
        self.sky.hide(SHADOW)

    def _label(self, text, size, colour, pos, hpr=(0, 0, 0), font=None, parent=None):
        t = TextNode("label")
        t.setText(text)
        t.setFont(font or self.font_head)
        t.setAlign(TextNode.ACenter)
        t.setTextColor(rgb(colour))
        n = (parent or self.render).attachNewNode(t)
        n.setScale(size)
        n.setPosHpr(*pos, *hpr)
        n.setShaderOff(20)
        n.setLightOff()
        n.setFogOff()
        n.setDepthOffset(1)
        return n

    def _site(self):
        m = Mesh()
        Mesh().box(3.5, -10, -0.42, 700, 700, 0.4, "#3B2A2C").build(     # yard
            self.render, rough=0.8).hide(SHADOW)
        m.box(3.5, -0.6, -0.02, 24.6, 17, 0.02, "#C9C4C0")               # hall floor
        for x in range(-8, 16, 4):
            m.box(x, -0.6, 0.0, 0.015, 17, 0.002, "#A19C99")
        for y in (-7, -3, 1, 5):
            m.box(3.5, y, 0.0, 24.6, 0.015, 0.002, "#A19C99")
        for sx in (-1, 1):                                               # truck lanes
            for sy in (-4.1, -1.9):
                m.box(3.5 + sx * 32, sy, -0.02, 39, 0.1, 0.012, "#D8B9A0")
        m.build(self.render, rough=0.5)

        w = Mesh()                                                       # back wall
        w.box(3.5, 8.0, 0, 24.6, 0.15, 8.2, "#B9A9A2")
        for i in range(62):
            w.box(-8.6 + i * 0.4, 7.9, 0, 0.08, 0.06, 8.2, "#CDBEB6")
        for sx in (-1, 1):
            w.box(3.5 + sx * 12.25, 6.2, 0, 0.15, 3.5, 8.2, "#B9A9A2")
        w.box(3.5, 7.78, 6.65, 11.6, 0.1, 1.0, "#17151F")
        for x in (-8.6, -2.6, 3.5, 9.6, 15.6):                           # roof frame
            w.beam((x, 7.9, 8.15), (x, 2.4, 8.15), 0.14, "#4A4550")
            w.beam((x, 7.9, 7.65), (x, 2.4, 7.95), 0.08, "#4A4550")
            for k in range(6):
                w.beam((x, 7.7 - k * 0.9, 7.68 + k * 0.05), (x, 7.25 - k * 0.9, 8.12), 0.05,
                       "#4A4550")
        for y in (2.4, 5.0):
            w.beam((-8.8, y, 8.25), (15.8, y, 8.25), 0.1, "#4A4550")
        w.build(self.render, rough=0.7)
        self._label("AUTOMATED WAREHOUSE  ·  CELL 01", 0.5, "#F3E9E2", (3.8, 7.72, 6.98))
        mark = Mesh().box(0, 0, -0.15, 0.3, 0.04, 0.3, ORANGE).build(
            self.render, glow=(ORANGE, 1.5))
        mark.setPosHpr(-1.7, 7.7, 7.15, 0, 0, 45)

        lamps = Mesh()
        for x in (-5.6, -1.6, 2.4, 6.4, 10.4, 13.4):
            for y in (2.9, 5.6):
                lamps.box(x, y, 7.75, 2.4, 0.12, 0.05, WHITE)
        lamps.build(self.render, glow=("#FFF1DC", 6)).hide(SHADOW)

        tape = Mesh()                                                    # floor tape
        for i in range(0, 44, 2):                                        # crane zone
            tape.box(-3.6 + i * 0.33, -0.95, 0.0, 0.33, 0.09, 0.006, YELLOW)
            tape.box(-3.27 + i * 0.33, -0.95, 0.0, 0.33, 0.09, 0.006, DARK)
        piece = CrateRobot.LENGTH / 220                                  # robot lane
        for i in range(220):
            x, y, h = CrateRobot.at(piece * i)
            tape.box(x, y, 0.0, piece * 1.12, 0.07, 0.006, "#3B3E4C", h)
        for sx in (0, 1):                                                # forklift bays
            for x, y, sw, sd in ((-7.6, -3, 0.07, 2.6), (-4.6, 1.75, 2.6, 0.07),
                                 (-4.6, -0.55, 2.6, 0.07)):
                tape.box(7 - x if sx else x, y, 0.0, sw, sd, 0.006, YELLOW)
        for x, y in ((-2.2, -2.6), (9.2, -2.6), (3.5, -2.6)):
            tape.box(x, y, 0.0, 1.5, 0.75, 0.005, STEEL)
        tape.build(self.render, rough=0.6)
        for text, x, y in (("IN 01", -2.2, -2.6), ("OUT 02", 9.2, -2.6), ("PICK 03", 3.5, -2.6)):
            self._label(text, 0.42, "#F1EFEA", (x, y - 0.13, 0.012), (0, -90, 0))

    def _rack(self, m, x0, bays, bay, y, depth, z0, levels, pitch, top):
        """Steel posts, bracing and orange beams."""
        for i in range(bays + 1):
            x = x0 + i * bay
            for s in (-1, 1):
                m.box(x, y + s * depth / 2, 0, 0.07, 0.07, top, STEEL)
            z = 0.2
            while z + 0.5 < top:
                m.beam((x, y - depth / 2, z), (x, y + depth / 2, z + 0.45), 0.03, STEEL)
                z += 0.5
        for k in range(levels):
            z = z0 + k * pitch
            for s in (-1, 1):
                m.box(x0 + bays * bay / 2, y + s * depth / 2, z - 0.11, bays * bay, 0.05, 0.1, ORANGE)

    def _background_racks(self):
        """Tall reserve racks: scenery only, the PLC does not control them."""
        m, rnd = Mesh(), random.Random(4)
        for y in (3.6, 5.9):
            self._rack(m, -3.5, 7, 2.0, y, 0.95, 0.2, 6, 1.02, 6.2)
            for bay in range(7):
                for k in range(6):
                    for j in (-0.48, 0.48):
                        if rnd.random() < 0.88:
                            add_pallet(m, -2.5 + bay * 2 + j, y, 0.2 + k * 1.02,
                                       rnd.random(), 0.86, 0.85, rnd.uniform(0.5, 0.82))
        # darker, so the 24 controlled bins in front stand out
        m.build(self.render, rough=0.65).setColorScale(0.34, 0.36, 0.46, 1)

    def _live_rack(self):
        m = Mesh()
        self._rack(m, 0.5, COLUMNS, 1.0, RACK_Y, 0.6, DECK, LEVELS, 0.8, 3.85)
        for i in range(COLUMNS + 1):                                     # yellow post guards
            m.box(0.5 + i, RACK_Y - 0.34, 0, 0.12, 0.05, 0.3, YELLOW)
        m.build(self.render, rough=0.45)
        for b in range(1, COLUMNS * LEVELS + 1):
            x, y = bin_xy(b)
            self._label(f"{b:02d}", 0.1, "#FFFFFF",
                        (x / 1000 - 0.36, RACK_Y - 0.335, DECK + y / 1000 - 0.095))

    def _conveyors(self):
        m, steel = Mesh(), Mesh()
        self.leds, self.beams = [], []
        for cx in (-1.0, 8.0):
            for s in (-1, 1):
                m.box(cx, RACK_Y + s * 0.4, DECK - 0.17, 2.9, 0.06, 0.15, NAVY)
            for x in (-1.25, 0, 1.25):
                for s in (-1, 1):
                    m.box(cx + x, RACK_Y + s * 0.38, 0, 0.07, 0.07, DECK - 0.15, "#4B4E5A")
            for i in range(20):
                x = cx - 1.38 + i * 0.145
                steel.tube((x, RACK_Y - 0.37, DECK - 0.055), (x, RACK_Y + 0.37, DECK - 0.055),
                           0.05, "#B9BCC2", sides=12)
            m.box(cx, RACK_Y - 0.52, 0.2, 0.34, 0.2, 0.2, ORANGE)        # motor
        for x in (-2.0, 0.0, 7.0, 9.0):                                  # photo-eyes
            sx = x - 0.32 if x in (-2.0, 7.0) else x + 0.3
            for s in (-1, 1):
                m.box(sx, RACK_Y + s * 0.47, 0.3, 0.05, 0.05, 0.42, DARK)
            pair = []
            for colour in ("#FF3B22", "#35E07A"):
                led = Mesh()
                for s in (-1, 1):
                    led.box(sx, RACK_Y + s * 0.47, 0.72, 0.07, 0.07, 0.07, DARK)
                pair.append(led.build(self.render, glow=(colour, 2)))
            self.leds.append(pair)
            beam = Mesh().box(sx, RACK_Y, 0.66, 0.012, 0.94, 0.012, "#FF3B22").build(
                self.render, glow=("#FF3B22", 3))
            beam.hide(SHADOW)
            self.beams.append(beam)
        m.build(self.render, rough=0.45)
        steel.build(self.render, rough=0.3, metal=0.75)
        self._label("INFEED", 0.13, "#FFFFFF", (-1.0, RACK_Y - 0.44, DECK - 0.135))
        self._label("OUTFEED", 0.13, "#FFFFFF", (8.0, RACK_Y - 0.44, DECK - 0.135))

    def _crane(self):
        rail = Mesh().box(3.5, 0, 0, 9.0, 0.09, 0.07, "#B4B8C0").box(
            3.5, 0, 4.42, 9.0, 0.08, 0.08, "#B4B8C0")
        for x in (-0.95, 7.95):
            rail.box(x, 0, 0, 0.12, 0.12, 4.5, "#B4B8C0")
        rail.build(self.render, rough=0.35, metal=0.5)
        fence = Mesh()
        for i in range(8):
            fence.box(-0.9 + i * 1.26, -0.72, 0, 0.05, 0.05, 0.95, YELLOW)
        for z in (0.45, 0.9):
            fence.box(3.51, -0.72, z, 8.85, 0.035, 0.05, YELLOW)
        fence.build(self.render, rough=0.5)

        self.crane = self.render.attachNewNode("crane")
        m = Mesh().box(0, 0, 0.07, 1.5, 0.3, 0.2, ORANGE)
        for s in (-1, 1):
            m.box(s * 0.52, 0, 0.27, 0.11, 0.16, 4.05, WHITE)
            m.tube((s * 0.62, -0.1, 0.09), (s * 0.62, 0.1, 0.09), 0.09, DARK)
        m.box(0, 0, 4.22, 1.2, 0.2, 0.14, ORANGE)
        m.tube((0, 0.09, 4.3), (0, 0.09, 4.62), 0.03, DARK)              # light tower
        m.box(0.86, 0, 0.27, 0.3, 0.3, 0.75, "#DAD9D6")                  # control cabinet
        m.box(0.86, -0.155, 0.75, 0.2, 0.01, 0.14, "#101018")
        m.build(self.crane, rough=0.35)
        self.carriage = self.crane.attachNewNode("carriage")
        c = Mesh().box(0, 0, -0.16, 0.92, 0.44, 0.07, NAVY)
        for s in (-1, 1):
            c.box(s * 0.44, 0, -0.16, 0.05, 0.26, 0.6, NAVY)
        c.build(self.carriage, rough=0.4)
        self.fork_mid = self.carriage.attachNewNode("mid")
        self.fork = self.carriage.attachNewNode("fork")
        for node, z in ((self.fork_mid, -0.088), (self.fork, -0.05)):
            f = Mesh()
            for s in (-1, 1):
                f.box(s * 0.2, 0, z, 0.13, 0.56, 0.036, "#A9ADB5")
            f.build(node, rough=0.3, metal=0.7)
        self.tower = {}
        for i, (name, colour) in enumerate((("run", "#35E07A"), ("wait", "#FFA51F"),
                                              ("fault", "#FF3B22"))):
            z = 4.62 + i * 0.24
            Mesh().tube((0, 0, z), (0, 0, z + 0.22), 0.115, "#3A3A42").build(self.crane)
            self.tower[name] = Mesh().tube((0, 0, z), (0, 0, z + 0.22), 0.12, DARK).build(
                self.crane, glow=(colour, 1.6))

    # --- camera ---
    def _camera(self):
        self.camLens.setFov(56)
        self.camLens.setNearFar(0.3, 900)
        self.camLens.setFilmOffset(0, 0.07)     # show more sky above the hall
        self.cam.node().setCameraMask(BitMask32.bit(0))
        home = [-24.0, 19.0, 23.0, 3.1, -1.2, 1.5]     # turn, tilt, distance, x, y, z
        self.view, self.goal, self.drag, self.mouse = home[:], home[:], None, None
        for key, button in (("mouse1", "orbit"), ("mouse3", "move"), ("mouse2", "move")):
            self.accept(key, self._set_drag, [button])
            self.accept(key + "-up", self._set_drag, [None])
        self.accept("wheel_up", self._zoom, [0.88])
        self.accept("wheel_down", self._zoom, [1.14])
        self.accept("home", lambda: self.goal.__setitem__(slice(None), home))
        self.accept("escape", self.userExit)
        self.accept("r", self.start)
        self.accept("l", self._lose_pallet)
        self.accept("f", lambda: setattr(self.plant.x, "fault", True))
        for key, name in (("e", "estop"), ("j", "jam_in"), ("k", "jam_out")):
            self.accept(key, lambda n=name: setattr(self.plant, n, not getattr(self.plant, n)))

    def _lose_pallet(self):
        if self.plant.fork:
            self.pallets.pop(self.plant.fork).removeNode()
            self.plant.fork = 0

    def _set_drag(self, mode):
        self.drag, self.mouse = mode, None

    def _zoom(self, factor):
        self.goal[2] = max(4, min(60, self.goal[2] * factor))

    def _move_camera(self, dt):
        if self.drag and self.mouseWatcherNode.hasMouse():
            m = self.mouseWatcherNode.getMouse()
            now = (m.x, m.y)
            if self.mouse:
                dx, dy = now[0] - self.mouse[0], now[1] - self.mouse[1]
                if self.drag == "orbit":
                    self.goal[0] -= dx * 110
                    self.goal[1] = max(4, min(88, self.goal[1] - dy * 70))
                else:
                    a, k = math.radians(self.goal[0]), self.goal[2] * 0.5
                    self.goal[3] -= (dx * math.cos(a) - dy * math.sin(a)) * k
                    self.goal[4] -= (dx * math.sin(a) + dy * math.cos(a)) * k
                    self.goal[3] = max(-14, min(21, self.goal[3]))
                    self.goal[4] = max(-10, min(8, self.goal[4]))
            self.mouse = now
        k = 1 - math.exp(-9 * dt)
        self.view = [v + (g - v) * k for v, g in zip(self.view, self.goal)]
        turn, tilt, far, x, y, z = self.view
        a, b = math.radians(turn), math.radians(tilt)
        self.camera.setPos(x + far * math.sin(a) * math.cos(b), y - far * math.cos(a) * math.cos(b),
                           z + far * math.sin(b))
        self.camera.lookAt(x, y, z)
        self.sky.setPos(self.camera.getPos())

    # --- every frame ---
    def advance(self, dt):
        """Move everything by dt seconds, as far as the PLC allows it."""
        link = self.link
        if link.plc_alive:
            self.leftover += dt
            while self.leftover >= 0.02:
                self.leftover -= 0.02
                self.plant.step(link.outputs, 0.02)
                link.sensors, link.numbers = self.plant.sensors(), self.plant.numbers()
            if link.mode == AUTO:
                for v in self.vehicles + self.robots:
                    v.step(dt)
        p = self.plant
        self.crane.setX(p.x.pos / 1000)
        self.carriage.setZ(DECK + p.y.pos / 1000)
        self.fork.setY(p.z.pos / 1000)
        self.fork_mid.setY(p.z.pos / 2000)
        for i, pos in p.infeed:
            self.pallets[i].setPosHpr(pos / 1000 - 2, RACK_Y, DECK, 0, 0, 0)
        for i, pos in p.outfeed:
            self.pallets[i].setPosHpr(pos / 1000 + 7, RACK_Y, DECK, 0, 0, 0)
        for b, i in p.bins.items():
            x, y = bin_xy(b)
            self.pallets[i].setPosHpr(x / 1000, RACK_Y, DECK + y / 1000, 0, 0, 0)
        if p.fork:
            self.pallets[p.fork].setPosHpr(p.x.pos / 1000, p.z.pos / 1000,
                                           DECK + p.y.pos / 1000 - 0.014, 0, 0, 0)
        bits = p.sensors()[1]
        for (idle, active), beam, bit in zip(self.leds, self.beams, (1, 2, 3, 4)):
            on = bits >> bit & 1
            active.show() if on else active.hide()
            idle.hide() if on else idle.show()
            beam.hide() if on else beam.show()
        lamp = ("fault" if p.crash or link.ready and link.alarms else
                "run" if link.ready and link.mode == AUTO else "wait")
        lit = p.crash or link.ready or time.monotonic() % 1 < 0.5
        for name, light in self.tower.items():
            light.show() if name == lamp and lit else light.hide()

    def _show_status(self):
        """The picture has no text, so the window title tells what is going on."""
        link = self.link
        if self.plant.crash:
            text = f"CRANE COLLISION: {self.plant.crash}. Press R to start over"
        elif not link.connected:
            text = f"Waiting for OpenPLC: no answer on port {PLC_PORT}"
        elif not link.ready:
            text = "Waiting for the warehouse program in OpenPLC"
        elif link.alarms:
            p = self.plant
            keys = [k for k, on in (("E", p.estop), ("J", p.jam_in), ("K", p.jam_out)) if on]
            text = "ALARM: " + ", ".join(a for i, a in enumerate(ALARMS) if link.alarms >> i & 1)
            text += f"   |   Press {' and '.join(keys)} here, then Reset" if keys else "   |   Press Reset"
        else:
            text = (f"OpenPLC: {MODES[link.mode] if link.mode < 4 else link.mode}   "
                    f"CODESYS: {'connected' if link.hmi_alive else 'not connected'}")
        if text != self.status:
            self.status = text
            print(text, flush=True)
            if hasattr(self.win, "requestProperties"):
                title = WindowProperties()
                title.setTitle("Automated warehouse   |   " + text)
                self.win.requestProperties(title)

    def _frame(self, task):
        dt = min(0.1, self.clock.getDt())
        self.advance(dt)
        self._move_camera(dt)
        self._show_status()
        self.sky.setShaderInput("drift", task.time * 0.004)
        return task.cont


if __name__ == "__main__":
    plc_link = PlcLink()
    plc_link.start()
    Simulator(plc_link).run()
