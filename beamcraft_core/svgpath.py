"""
SVG path data and transforms, without third-party dependencies.

Replaces svgpathtools, which pulled SciPy (about 70 MB) into the
executable for features BeamCraft never used.

parse_path(d)       -> list of Subpath (segments + closed flag)
parse_transform(tf) -> 3x3 numpy matrix
rect_d(...), ellipse_d(...) -> path data for <rect>, <circle>, <ellipse>

Points are complex numbers (x + 1j*y), in user units, Y down (SVG).
"""

import math
import re

import numpy as np

# ---------------------------------------------------------------- segments --


class Line:
    __slots__ = ("start", "end")
    is_line = True

    def __init__(self, start, end):
        self.start, self.end = start, end

    def point(self, t):
        return self.start + (self.end - self.start) * t

    def degenerate(self):
        return abs(self.end - self.start) < 1e-12


class Quadratic:
    __slots__ = ("start", "control", "end")
    is_line = False

    def __init__(self, start, control, end):
        self.start, self.control, self.end = start, control, end

    def point(self, t):
        u = 1 - t
        return u * u * self.start + 2 * u * t * self.control + t * t * self.end

    def degenerate(self):
        return max(abs(self.control - self.start), abs(self.end - self.start)) < 1e-12


class Cubic:
    __slots__ = ("start", "c1", "c2", "end")
    is_line = False

    def __init__(self, start, c1, c2, end):
        self.start, self.c1, self.c2, self.end = start, c1, c2, end

    def point(self, t):
        u = 1 - t
        return (u * u * u * self.start + 3 * u * u * t * self.c1
                + 3 * u * t * t * self.c2 + t * t * t * self.end)

    def degenerate(self):
        s = self.start
        return max(abs(self.c1 - s), abs(self.c2 - s), abs(self.end - s)) < 1e-12


class Arc:
    """Elliptical arc, from the SVG endpoint parameters (SVG 1.1, F.6)."""
    __slots__ = ("start", "end", "center", "rx", "ry", "phi", "theta", "delta")
    is_line = False

    def __init__(self, start, rx, ry, rotation_deg, large, sweep, end):
        self.start, self.end = start, end
        rx, ry = abs(rx), abs(ry)
        phi = math.radians(rotation_deg % 360.0)
        self.phi = phi
        cp, sp = math.cos(phi), math.sin(phi)
        dx2 = (start.real - end.real) / 2.0
        dy2 = (start.imag - end.imag) / 2.0
        x1p = cp * dx2 + sp * dy2
        y1p = -sp * dx2 + cp * dy2
        # radii too small: scale them up (F.6.6)
        lam = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
        if lam > 1:
            s = math.sqrt(lam)
            rx, ry = rx * s, ry * s
        self.rx, self.ry = rx, ry
        num = rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p
        den = rx * rx * y1p * y1p + ry * ry * x1p * x1p
        coef = math.sqrt(max(0.0, num / den)) if den > 0 else 0.0
        if bool(large) == bool(sweep):
            coef = -coef
        cxp = coef * rx * y1p / ry
        cyp = -coef * ry * x1p / rx
        cx = cp * cxp - sp * cyp + (start.real + end.real) / 2.0
        cy = sp * cxp + cp * cyp + (start.imag + end.imag) / 2.0
        self.center = complex(cx, cy)

        def ang(ux, uy, vx, vy):
            a = math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)
            return a

        ux, uy = (x1p - cxp) / rx, (y1p - cyp) / ry
        vx, vy = (-x1p - cxp) / rx, (-y1p - cyp) / ry
        self.theta = ang(1.0, 0.0, ux, uy)
        delta = ang(ux, uy, vx, vy)
        if not sweep and delta > 0:
            delta -= 2 * math.pi
        elif sweep and delta < 0:
            delta += 2 * math.pi
        self.delta = delta

    def point(self, t):
        if t <= 0:
            return self.start
        if t >= 1:
            return self.end
        a = self.theta + self.delta * t
        x, y = self.rx * math.cos(a), self.ry * math.sin(a)
        cp, sp = math.cos(self.phi), math.sin(self.phi)
        return self.center + complex(cp * x - sp * y, sp * x + cp * y)

    def degenerate(self):
        return abs(self.end - self.start) < 1e-12


class Subpath(list):
    """Connected segments; closed=True when the path data closed it (Z)."""

    def __init__(self, segs=(), closed=False):
        super().__init__(segs)
        self.closed = closed

    def isclosed(self):
        return self.closed or (len(self) > 0 and abs(self[0].start - self[-1].end) < 1e-9)


# ------------------------------------------------------------------ parser --

_CMD = set("MmZzLlHhVvCcSsQqTtAa")
_NUM = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_SEP = " \t\r\n,"


class _Reader:
    def __init__(self, d):
        self.d = d
        self.i = 0
        self.n = len(d)

    def skip(self):
        d, i, n = self.d, self.i, self.n
        while i < n and d[i] in _SEP:
            i += 1
        self.i = i

    def command(self):
        self.skip()
        if self.i < self.n and self.d[self.i] in _CMD:
            c = self.d[self.i]
            self.i += 1
            return c
        return None

    def has_number(self):
        self.skip()
        if self.i >= self.n:
            return False
        c = self.d[self.i]
        return c.isdigit() or c in "+-."

    def number(self):
        self.skip()
        m = _NUM.match(self.d, self.i)
        if not m:
            raise ValueError(f"number expected at {self.i} in path data")
        self.i = m.end()
        return float(m.group())

    def flag(self):
        # arc flags may be written without separators: "a1 1 0 01 5 5"
        self.skip()
        if self.i < self.n and self.d[self.i] in "01":
            self.i += 1
            return self.d[self.i - 1] == "1"
        raise ValueError(f"arc flag expected at {self.i} in path data")


def parse_path(d):
    """Path data -> list of Subpath. Raises ValueError on malformed data
    (what was read before the error is kept, as browsers do, when at least
    one segment exists)."""
    r = _Reader(d or "")
    subs = []
    cur = None                    # current Subpath
    pos = 0j
    start = 0j
    last_ctrl = None              # for S / T reflection
    last_cmd = ""
    cmd = None

    def add(seg):
        nonlocal cur
        if cur is None:
            cur = Subpath()
            subs.append(cur)
        cur.append(seg)

    try:
        while True:
            c = r.command()
            if c is None:
                if r.i >= r.n:
                    break
                if cmd is None or not r.has_number():
                    raise ValueError(f"unexpected character {r.d[r.i]!r} in path data")
                c = cmd                  # implicit repetition
            elif c in "Zz":
                if cur is not None and len(cur):
                    if abs(pos - start) > 1e-12:
                        add(Line(pos, start))
                    cur.closed = True
                pos = start
                cur = None
                cmd = None
                last_cmd = c
                last_ctrl = None
                continue
            rel = c.islower()
            C = c.upper()
            base = pos if rel else 0j
            if C == "M":
                p = complex(r.number(), r.number()) + base
                pos = start = p
                cur = None
                cmd = "l" if rel else "L"       # following pairs are line-tos
                last_cmd = C
                last_ctrl = None
                continue
            cmd = c
            if C == "L":
                p = complex(r.number(), r.number()) + base
                add(Line(pos, p))
                pos = p
                last_ctrl = None
            elif C == "H":
                x = r.number() + (pos.real if rel else 0.0)
                p = complex(x, pos.imag)
                add(Line(pos, p))
                pos = p
                last_ctrl = None
            elif C == "V":
                y = r.number() + (pos.imag if rel else 0.0)
                p = complex(pos.real, y)
                add(Line(pos, p))
                pos = p
                last_ctrl = None
            elif C == "C":
                c1 = complex(r.number(), r.number()) + base
                c2 = complex(r.number(), r.number()) + base
                p = complex(r.number(), r.number()) + base
                add(Cubic(pos, c1, c2, p))
                last_ctrl, pos = c2, p
            elif C == "S":
                c1 = 2 * pos - last_ctrl if last_cmd in ("C", "S") and last_ctrl is not None else pos
                c2 = complex(r.number(), r.number()) + base
                p = complex(r.number(), r.number()) + base
                add(Cubic(pos, c1, c2, p))
                last_ctrl, pos = c2, p
            elif C == "Q":
                q = complex(r.number(), r.number()) + base
                p = complex(r.number(), r.number()) + base
                add(Quadratic(pos, q, p))
                last_ctrl, pos = q, p
            elif C == "T":
                q = 2 * pos - last_ctrl if last_cmd in ("Q", "T") and last_ctrl is not None else pos
                p = complex(r.number(), r.number()) + base
                add(Quadratic(pos, q, p))
                last_ctrl, pos = q, p
            elif C == "A":
                rx, ry, rot = r.number(), r.number(), r.number()
                large, sweep = r.flag(), r.flag()
                p = complex(r.number(), r.number()) + base
                if abs(p - pos) < 1e-12:
                    pass                                   # omitted (SVG F.6.2)
                elif rx == 0 or ry == 0:
                    add(Line(pos, p))                      # straight line (F.6.2)
                else:
                    add(Arc(pos, rx, ry, rot, large, sweep, p))
                pos = p
                last_ctrl = None
            last_cmd = C
    except ValueError:
        if not any(len(s) for s in subs):
            raise
    return [s for s in subs if len(s)]


# --------------------------------------------------------------- transforms --

_TF = re.compile(r"(matrix|translate|scale|rotate|skewX|skewY)\s*\(([^)]*)\)", re.I)


def parse_transform(tf):
    """SVG transform list -> 3x3 matrix (applied right to left, as in SVG)."""
    m = np.identity(3)
    if (tf or "").strip().lower() in ("", "none"):
        return m
    found = False
    for name, args in _TF.findall(tf or ""):
        v = [float(x) for x in _NUM.findall(args)]
        name = name.lower()
        t = np.identity(3)
        if name == "matrix" and len(v) == 6:
            t = np.array([[v[0], v[2], v[4]], [v[1], v[3], v[5]], [0, 0, 1.0]])
        elif name == "translate" and v:
            t[0, 2] = v[0]
            t[1, 2] = v[1] if len(v) > 1 else 0.0
        elif name == "scale" and v:
            t[0, 0] = v[0]
            t[1, 1] = v[1] if len(v) > 1 else v[0]
        elif name == "rotate" and v:
            a = math.radians(v[0])
            c, s = math.cos(a), math.sin(a)
            r = np.array([[c, -s, 0], [s, c, 0], [0, 0, 1.0]])
            if len(v) >= 3:
                cx, cy = v[1], v[2]
                t = (np.array([[1, 0, cx], [0, 1, cy], [0, 0, 1.0]]) @ r
                     @ np.array([[1, 0, -cx], [0, 1, -cy], [0, 0, 1.0]]))
            else:
                t = r
        elif name == "skewx" and v:
            t[0, 1] = math.tan(math.radians(v[0]))
        elif name == "skewy" and v:
            t[1, 0] = math.tan(math.radians(v[0]))
        else:
            raise ValueError(f"bad transform {name}({args})")
        m = m @ t
        found = True
    if not found and (tf or "").strip():
        raise ValueError(f"unreadable transform {tf!r}")
    return m


# ------------------------------------------------------------------ shapes --

def rect_d(x, y, w, h, rx=0.0, ry=0.0):
    if rx > 0 and ry > 0:
        return (f"M{x + rx},{y} H{x + w - rx} A{rx},{ry} 0 0 1 {x + w},{y + ry} "
                f"V{y + h - ry} A{rx},{ry} 0 0 1 {x + w - rx},{y + h} "
                f"H{x + rx} A{rx},{ry} 0 0 1 {x},{y + h - ry} "
                f"V{y + ry} A{rx},{ry} 0 0 1 {x + rx},{y} Z")
    return f"M{x},{y} H{x + w} V{y + h} H{x} Z"


def ellipse_d(cx, cy, rx, ry):
    return (f"M{cx - rx},{cy} A{rx},{ry} 0 1 0 {cx + rx},{cy} "
            f"A{rx},{ry} 0 1 0 {cx - rx},{cy} Z")
