# BeamCraft - Grbl v1.1 machine connection (serial / network)
# Copyright (c) 2026  Tarfu Air - GPL-3.0-or-later
"""
Connection to a Grbl v1.1 controller (see the Grbl v1.1 Interface and
Commands wiki pages):

* streaming with the character-counting protocol: several lines are sent in
  advance as long as the unacknowledged characters fit in Grbl's 128-byte
  serial receive buffer, so the 16-block planner buffer never starves;
* status reports polled with '?' at 5 Hz (state, position, feed, power,
  overrides);
* realtime commands: feed hold '!', cycle start '~', soft reset 0x18,
  jog cancel 0x85, feed / spindle (laser power) overrides 0x90..0x9D;
* jogging ($J=), homing ($H), alarm unlock ($X), work zero (G10 L20),
  framing (jog around the job bounds with the laser off).

No GUI code here: events are delivered through a thread-safe queue
(`events`) that the GUI polls.  Each event is a tuple (kind, payload):
    ("line", str)          raw line received (console)
    ("sent", str)          line sent (console)
    ("status", dict)       parsed status report
    ("alarm", str)  ("error", str)  ("welcome", str)  ("msg", str)
    ("progress", (acked, total))
    ("job", "started" | "done" | "stopped" | "paused-error")
    ("pointer", True | False)  aiming dot on / off
    ("pointer-error", str)     the aiming move was refused: the laser stayed off
    ("offsets", (x, y, z))     work offset read with $# (G54 + G92)
    ("disconnected", reason)
"""

import queue
import re
import threading
import time
from collections import deque

try:
    import serial
    from serial.tools import list_ports
except ImportError:   # pragma: no cover
    serial = None
    list_ports = None

RX_BUFFER = 128          # Grbl serial receive buffer (bytes)
POLL_HZ = 5.0            # status query rate recommended by the Grbl wiki

RT_RESET = b"\x18"
RT_STATUS = b"?"
RT_HOLD = b"!"
RT_RESUME = b"~"
RT_JOG_CANCEL = b"\x85"
RT_FEED = {"reset": b"\x90", "+10": b"\x91", "-10": b"\x92", "+1": b"\x93", "-1": b"\x94"}
RT_POWER = {"reset": b"\x99", "+10": b"\x9a", "-10": b"\x9b", "+1": b"\x9c", "-1": b"\x9d"}

ERRORS = {
    1: "Expected command letter", 2: "Bad number format", 3: "Invalid $ statement",
    4: "Negative value", 5: "Homing not enabled", 6: "Step pulse too short",
    7: "EEPROM read fail", 8: "Not idle", 9: "G-code locked (alarm or jog)",
    10: "Soft limits need homing", 11: "Line too long", 12: "Step rate too high",
    13: "Safety door open", 14: "Build info / startup line too long",
    15: "Jog target exceeds travel", 16: "Invalid jog command", 17: "Laser mode needs PWM",
    20: "Unsupported command", 21: "Modal group violation", 22: "Undefined feed rate",
    23: "Integer value required", 24: "Two G-codes need axis words",
    25: "Repeated word", 26: "No axis words", 27: "Invalid line number",
    28: "Missing value word", 29: "G59.x not supported", 30: "G53 needs G0/G1",
    31: "Unused axis words", 32: "G2/G3 need an in-plane axis word",
    33: "Invalid motion target (arc)", 34: "Arc radius error", 35: "G2/G3 need an offset",
    36: "Unused value words", 37: "G43.1 needs an axis", 38: "Tool number too large",
}
ALARMS = {
    1: "Hard limit triggered", 2: "Soft limit: target out of travel",
    3: "Reset while in motion: position lost, re-home", 4: "Probe fail (initial state)",
    5: "Probe fail (no contact)", 6: "Homing fail: reset during cycle",
    7: "Homing fail: door opened", 8: "Homing fail: pull-off did not clear switch",
    9: "Homing fail: switch not found",
    10: "Homing fail: second switch not found (dual axis)",
}
# what to do after each alarm (Grbl v1.1 Interface wiki: limit alarms need a
# reset first; after 1 and 3 the position is lost, re-homing is recommended)
ALARM_HELP = {
    1: "press Reset, then Home", 2: "press Reset, then Unlock or Home",
    3: "press Reset, then Home",
}

# Lines that read or write Grbl's EEPROM must use send-response, never
# character counting: while Grbl accesses the EEPROM its serial interrupt is
# disabled and incoming characters can be lost (Grbl v1.1 Interface wiki:
# G10 L2/L20, G28.1, G30.1, $x=, $I=, $Nx=, $RST= and G54-G59, G28, G30,
# $$, $I, $N, $#).  Every '$' system command except jogging is treated so.
_SYNC_G = re.compile(r"G0*(10\s*L0*(2|20)|28|30|5[4-9])(?!\d)", re.I)


def needs_sync(line):
    """True for a line that must be sent alone: Grbl buffer empty before, and
    nothing else sent until its ok / error."""
    t = line.strip().upper()
    if t.startswith("$"):
        return not t.startswith("$J=")
    return bool(_SYNC_G.search(re.sub(r"\(.*?\)|;.*", "", t)))


def list_serial_ports():
    if list_ports is None:
        return []
    return [p.device for p in list_ports.comports()]


def parse_status(text):
    """'<Idle|MPos:1,2,3|FS:0,0|WCO:..|Ov:..>' -> dict."""
    body = text.strip().lstrip("<").rstrip(">")
    parts = body.split("|")
    st = {"state": parts[0]}
    for p in parts[1:]:
        if ":" not in p:
            continue
        k, v = p.split(":", 1)
        vals = v.split(",")
        try:
            if k in ("MPos", "WPos", "WCO"):
                st[k] = tuple(float(x) for x in vals)
            elif k == "FS":
                st["feed"], st["power"] = float(vals[0]), float(vals[1])
            elif k == "F":
                st["feed"] = float(vals[0])
            elif k == "Ov":
                st["Ov"] = tuple(int(float(x)) for x in vals)
            elif k == "Bf":
                st["Bf"] = tuple(int(x) for x in vals)
            else:
                st[k] = v
        except ValueError:
            st[k] = v
    return st


def clean_gcode(lines):
    """Strips comments, blank lines and spaces (fewer bytes to stream)."""
    out = []
    for raw in lines:
        txt = re.sub(r"\(.*?\)", "", raw.split(";", 1)[0]).strip()
        if txt:
            out.append(txt)
    return out


class Ticket:
    """Acknowledgement of one sent line: wait() returns True for 'ok'."""
    __slots__ = ("line", "event", "ok", "msg")

    def __init__(self, line):
        self.line = line
        self.event = threading.Event()
        self.ok = None
        self.msg = ""

    def done(self, ok, msg=""):
        self.ok, self.msg = ok, msg
        self.event.set()

    def wait(self, timeout=None):
        if not self.event.wait(timeout):
            return None          # no answer (yet)
        return self.ok


_OFFSET_RE = re.compile(r"^\[(G5[4-9]|G28|G30|G92|TLO):([-\d.,]+)")


class GrblConnection:
    def __init__(self):
        self.ser = None
        self.events = queue.Queue()
        self._lock = threading.Lock()          # serial writes
        self._cv = threading.Condition()       # buffer accounting
        self._pending = deque()                # (length, is_job, ticket, sync) of unacknowledged lines
        self._sync_busy = False                # a send-response line is waiting for its answer
        self._outbox = queue.Queue()           # console / button commands, sent in order
        self._used = 0
        self._stop = threading.Event()
        self._threads = []
        self.wco = (0.0, 0.0, 0.0)
        self._offsets = {}                     # from $#: G54, G92, TLO
        self._wco_seen = False                 # the firmware reports WCO in status
        self.status = {}
        # job
        self._job = None
        self._job_idx = 0
        self._job_acked = 0
        self._job_paused = False
        self._job_thread = None
        self.last_error = None
        self.last_alarm = None
        self.grbl_settings = {}                # $n=value read from Grbl ($$)
        # aiming pointer
        self._pointer_seq = 0
        self.pointer_active = False

    # ------------------------------------------------------------ link ---
    @property
    def connected(self):
        return self.ser is not None

    def connect(self, port, baud=115200, timeout=0.1):
        """port: 'COM3', '/dev/ttyUSB0', or a pyserial URL ('socket://192.168.1.20:23')."""
        if serial is None:
            raise RuntimeError("pyserial is not installed (pip install pyserial).")
        if "://" in port:
            self.ser = serial.serial_for_url(port, baudrate=baud, timeout=timeout)
        else:
            self.ser = serial.Serial(port, baudrate=baud, timeout=timeout)
        self._stop.clear()
        self._reset_counters()
        self._outbox = queue.Queue()
        for target in (self._reader, self._poller, self._sender):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)
        self._wco_seen = False
        self._offsets = {}
        self._welcomed = False
        self.status = {}
        # No blank "wake-up" lines: Grbl answers "ok" to each of them, and an
        # unexpected "ok" would shift the acknowledgement of the next commands.
        # Boards that reset on connection send their welcome line, which
        # triggers request_offsets(); for the others, ask now.
        threading.Timer(1.0, self._initial_offsets).start()

    def _initial_offsets(self):
        # only if Grbl already answers status queries (= it did not reset):
        # a line sent during a reboot would be lost
        if (self.connected and not self.job_running and not self._welcomed
                and self.status and not self._offsets):
            self.request_offsets()
            self.request_settings()

    def request_settings(self):
        """Reads Grbl's settings ($$, send-response): $32 laser mode, $30 max S, $13 units."""
        if self.connected and not self.job_running:
            self._outbox.put(("$$", None))

    def setting_problems(self, max_power):
        """Checks Grbl's settings against what BeamCraft's G-code expects."""
        g = self.grbl_settings
        out = []
        if g.get(32) is not None and int(g[32]) != 1:
            out.append("Grbl laser mode is off ($32=0): the laser stays on during G0 moves and "
                       "stops at every pause. Send $32=1.")
        if g.get(30) is not None and abs(g[30] - max_power) > 1e-6:
            out.append(f"Grbl max power $30={g[30]:g} but BeamCraft uses S{max_power:g} as 100 %: "
                       "the powers will be wrong. Set the same value in Settings.")
        if g.get(13) is not None and int(g[13]) != 0:
            out.append("Grbl reports positions in inches ($13=1): the position display and the "
                       "aiming dot expect mm. Send $13=0.")
        return out

    def request_offsets(self):
        """Asks the work offsets ($#): keeps the work position right even with
        firmwares that seldom (or never) put WCO in their status reports."""
        if not self.connected or self.job_running:
            return None
        self._outbox.put(("$#", None))
        return True

    def disconnect(self, reason="closed"):
        if self.pointer_active and self.ser is not None:
            try:
                self._write(b"M5 S0\n")
            except Exception:
                pass
        self.pointer_active = False
        self._pointer_seq += 1
        self._stop.set()
        self.stop_job(reset=False, notify=False)
        ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass
        with self._cv:
            self._cv.notify_all()
        self.events.put(("disconnected", reason))

    def _write(self, data):
        ser = self.ser
        if ser is None:
            return False
        try:
            with self._lock:
                ser.write(data)
            return True
        except Exception as e:  # cable unplugged...
            self.disconnect(f"write error: {e}")
            return False

    def _reset_counters(self):
        with self._cv:
            for _n, _j, t, _s in self._pending:
                if t is not None:
                    t.done(False, "reset")
            self._pending.clear()
            self._used = 0
            self._sync_busy = False
            self._cv.notify_all()

    # --------------------------------------------------------- threads ---
    def _poller(self):
        period = 1.0 / POLL_HZ
        while not self._stop.is_set():
            self._write(RT_STATUS)
            self._stop.wait(period)

    def _reader(self):
        buf = b""
        while not self._stop.is_set():
            ser = self.ser
            if ser is None:
                return
            try:
                # read what is there, or wait for 1 byte: returns as soon as
                # Grbl answers (read(256) would wait for 256 bytes or the
                # timeout, delaying each 'ok' by up to 100 ms and starving
                # Grbl's planner on short segments)
                chunk = ser.read(max(1, ser.in_waiting))
            except Exception as e:
                if not self._stop.is_set():
                    self.disconnect(f"read error: {e}")
                return
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("ascii", "replace").strip()
                if line:
                    self._handle(line)

    def _ack(self, ok=True, msg=""):
        ticket = None
        with self._cv:
            if self._pending:
                n, is_job, ticket, sync = self._pending.popleft()
                self._used -= n
                if sync:
                    self._sync_busy = False
                if is_job:
                    self._job_acked += 1
            self._cv.notify_all()
        if ticket is not None:
            ticket.done(ok, msg)

    def _handle(self, line):
        if line.startswith("<"):
            st = parse_status(line)
            if "WCO" in st:
                self.wco = st["WCO"]
                self._wco_seen = True
            if "MPos" in st:
                st["WPos"] = tuple(m - w for m, w in zip(st["MPos"], self.wco))
            elif "WPos" in st:
                st["MPos"] = tuple(p + w for p, w in zip(st["WPos"], self.wco))
            self.status = st
            self.events.put(("status", st))
            return
        self.events.put(("line", line))
        ms = re.match(r"^\$(\d+)=([-+]?\d*\.?\d+)", line)
        if ms:
            self.grbl_settings[int(ms.group(1))] = float(ms.group(2))
            return
        m = _OFFSET_RE.match(line)
        if m:
            self._offset_line(m.group(1), m.group(2))
            return
        if line == "ok":
            self._ack(True)
        elif line.startswith("error:"):
            code = line[6:]
            try:
                desc = ERRORS.get(int(code), "")
            except ValueError:
                desc = ""
            self.last_error = f"{line} {desc}".strip()
            self._ack(False, self.last_error)
            self.events.put(("error", self.last_error))
            if self._job is not None and not self._job_paused:
                # stop feeding new lines; the user decides to resume or stop
                self._job_paused = True
                self.events.put(("job", "paused-error"))
        elif line.startswith("ALARM:"):
            try:
                desc = ALARMS.get(int(line[6:]), "")
            except ValueError:
                desc = ""
            self.events.put(("alarm", f"{line} {desc}".strip()))
            try:
                self.last_alarm = int(line[6:])
            except ValueError:
                self.last_alarm = None
            if self._job is not None:
                self._abort_job("stopped")
        elif line.startswith("Grbl"):
            # welcome message: Grbl was reset, its buffers are empty
            self._reset_counters()
            if self._job is not None:
                self._abort_job("stopped")
            self._welcomed = True
            self.events.put(("welcome", line))
            threading.Timer(0.2, lambda: (self.request_offsets(), self.request_settings())).start()
        elif line.startswith("[MSG:"):
            self.events.put(("msg", line[5:].rstrip("]")))

    def _offset_line(self, key, vals):
        try:
            v = tuple(float(x) for x in vals.split(","))
        except ValueError:
            return
        if key == "TLO":
            v = (0.0, 0.0, v[0] if v else 0.0)
        v = (tuple(v) + (0.0, 0.0, 0.0))[:3]
        self._offsets[key] = v
        if key in ("G54", "G92", "TLO") and "G54" in self._offsets:
            # Grbl: WCO = active work offset (G54 by default) + G92 + tool length offset.
            g54 = self._offsets["G54"]
            g92 = self._offsets.get("G92", (0.0, 0.0, 0.0))
            tlo = self._offsets.get("TLO", (0.0, 0.0, 0.0))
            wco = tuple(a + b + c for a, b, c in zip(g54, g92, tlo))
            if wco != tuple(self.wco):
                self.wco = wco
                st = dict(self.status)
                if "MPos" in st:
                    st["WPos"] = tuple(m - w for m, w in zip(st["MPos"], wco))
                    self.status = st
                    self.events.put(("status", st))
                self.events.put(("offsets", wco))

    # ---------------------------------------------------------- sending ---
    def send_line(self, line, is_job=False, wait=True, ticket=False):
        """
        Character-counting send of one line. Blocks while Grbl's RX buffer is
        full (unless wait=False). With ticket=True, returns a Ticket that is
        completed by Grbl's 'ok' / 'error:' for this line (None if not sent).
        """
        data = (line.strip() + "\n").encode("ascii", "replace")
        n = len(data)
        if n >= RX_BUFFER:
            raise ValueError(f"line too long for Grbl ({n} bytes)")
        sync = needs_sync(line)
        given = ticket if isinstance(ticket, Ticket) else None
        with self._cv:
            while (self._sync_busy or (sync and self._pending)
                   or self._used + n > RX_BUFFER - 1):
                if self._stop.is_set() or self.ser is None or (is_job and self._job is None):
                    return False
                if not wait:
                    return None if ticket else False
                self._cv.wait(0.2)
            tk = given or (Ticket(line.strip()) if ticket else None)
            self._pending.append((n, is_job, tk, sync))
            self._used += n
            if sync:
                self._sync_busy = True
        ok = self._write(data)
        if ok and not is_job:
            self.events.put(("sent", line.strip()))
        if ticket:
            return tk if ok else None
        return ok

    def command(self, line, ticket=False):
        """
        Console / button command (refused while a job is streaming). Never
        blocks the caller: commands go through a queue and a sender thread,
        which waits when Grbl's buffer is full or a send-response command is
        pending. Returns a Ticket (completed by Grbl's ok / error).
        """
        if not self.connected:
            raise RuntimeError("Not connected.")
        if self.job_running:
            raise RuntimeError("A job is running.")
        tk = Ticket(line.strip())
        self._outbox.put((line, tk))
        up = line.upper().replace(" ", "")
        if "G10" in up or "G92" in up or up.startswith("$RST"):
            # the work zero changed: show it at once, even if the firmware
            # does not send WCO in its next status reports
            self._outbox.put(("$#", None))
        return tk

    def _sender(self):
        while not self._stop.is_set():
            try:
                line, tk = self._outbox.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                res = self.send_line(line, ticket=tk if tk is not None else False)
            except Exception as e:
                res = None
                self.events.put(("error", f"{line}: {e}"))
            if tk is not None and not res:
                tk.done(False, "not sent")
        while True:                    # disconnected: fail what is left
            try:
                _l, tk = self._outbox.get_nowait()
            except queue.Empty:
                break
            if tk is not None:
                tk.done(False, "not connected")

    def realtime(self, byte):
        return self._write(byte)

    # ------------------------------------------------------- shortcuts ---
    def home(self):
        return self.command("$H")

    def unlock(self):
        return self.command("$X")

    def set_zero(self):
        return self.command("G10 L20 P1 X0 Y0")

    def goto_zero(self, feed=3000):
        self.pointer_off()
        self._laser_off_before_move()
        return self.command(f"$J=G90 G21 X0 Y0 F{feed:g}")

    def _laser_off_before_move(self):
        """Grbl laser mode: jogs inherit the laser state. If the status shows
        the laser (spindle) enabled, switch it off before moving."""
        if any(ch in str(self.status.get("A", "")) for ch in "SC"):
            self.command("M5 S0")

    def jog(self, dx=0.0, dy=0.0, feed=1000):
        self.pointer_off()
        self._laser_off_before_move()
        words = []
        if dx:
            words.append(f"X{dx:.3f}")
        if dy:
            words.append(f"Y{dy:.3f}")
        if not words:
            return False
        return self.command(f"$J=G91 G21 {' '.join(words)} F{feed:g}")

    def jog_cancel(self):
        return self.realtime(RT_JOG_CANCEL)

    def frame(self, bounds, feed=3000):
        """Jog around the job rectangle (work coordinates), laser off."""
        self.pointer_off()
        self._laser_off_before_move()
        x0, y0, x1, y1 = bounds
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)):
            self.command(f"$J=G90 G21 X{x:.3f} Y{y:.3f} F{feed:g}")

    def feed_override(self, which):
        return self.realtime(RT_FEED[which])

    def power_override(self, which):
        return self.realtime(RT_POWER[which])

    # --------------------------------------------------------- pointer ---
    def pointer_at(self, x, y, s_value, feed=3000.0, timeout=20.0):
        """
        Moves to (x, y) (work coordinates) with the laser off, then lights a
        low-power dot to check the position: M3 (constant power) is used
        because M4 turns the laser off when the machine does not move, and
        G1 is the active motion mode (Grbl only fires in G1/G2/G3).
        The dot is switched off after `timeout` seconds, by pointer_off(),
        by any job / reset, or if the machine leaves the Idle state.
        """
        if not self.connected:
            raise RuntimeError("Not connected.")
        if self.job_running:
            raise RuntimeError("A job is running.")
        st = self.status.get("state", "")
        if st.startswith(("Alarm", "Door")):
            raise RuntimeError(f"The laser is in {st} state: unlock it first.")
        self.pointer_off()
        self._pointer_seq += 1
        seq = self._pointer_seq
        tx, ty = float(x), float(y)

        def fail(msg, force=False):
            if force or seq == self._pointer_seq:
                self.events.put(("pointer-error", msg))

        def run():
            # 1. move there, laser off; the laser is never lit if Grbl refuses
            #    the move (error:15 target beyond travel with soft limits...)
            if any(ch in str(self.status.get("A", "")) for ch in "SC"):
                self.send_line("M5 S0")         # jogs inherit the laser state
            tk = self.send_line(f"$J=G90 G21 X{tx:.3f} Y{ty:.3f} F{feed:g}", ticket=True)
            if tk is None:
                return fail("The move could not be sent.")
            res = tk.wait(10.0)
            if seq != self._pointer_seq or not self.connected:
                return
            if res is None:
                return fail("No answer from the laser to the move: aiming dot cancelled.")
            if not res:
                return fail(f"The laser refused the move ({tk.msg}): aiming dot cancelled.")
            # 2. wait for the end of the move
            t0 = time.monotonic()
            while True:
                if seq != self._pointer_seq or not self.connected:
                    return
                state = self.status.get("state", "")
                if state.startswith(("Alarm", "Door")):
                    return fail(f"The laser is in {state} state: aiming dot cancelled.")
                wp = self.status.get("WPos")
                if (state.startswith("Idle") and wp is not None
                        and abs(wp[0] - tx) < 0.05 and abs(wp[1] - ty) < 0.05):
                    break
                if time.monotonic() - t0 > 300:
                    return fail("The head did not reach the point: aiming dot cancelled.")
                if state.startswith("Idle") and time.monotonic() - t0 > 2.0:
                    # stopped elsewhere (jog cancelled, position not reported...)
                    time.sleep(0.4)
                    wp = self.status.get("WPos")
                    if self.status.get("state", "").startswith("Idle") and (
                            wp is None or abs(wp[0] - tx) >= 0.05 or abs(wp[1] - ty) >= 0.05):
                        return fail("The head stopped before the point: aiming dot cancelled.")
                time.sleep(0.05)
            if seq != self._pointer_seq or not self.connected or self.job_running:
                return
            # 3. light the dot: G1 modal (Grbl only fires in G1/G2/G3), M3 constant power
            t1 = self.send_line("G90 G1 F1000", ticket=True)
            if t1 is None or not t1.wait(5.0):
                return fail("The laser refused G1: aiming dot cancelled.")
            if seq != self._pointer_seq or not self.connected:
                return
            self.pointer_active = True          # from here pointer_off() sends M5
            t2 = self.send_line(f"M3 S{s_value:.1f}", ticket=True)
            if t2 is None or not t2.wait(5.0):
                self.pointer_off()
                return fail(f"The laser refused M3 ({t2.msg if t2 else 'not sent'}).", force=True)
            if seq != self._pointer_seq:
                return
            self.events.put(("pointer", True))
            t3 = time.monotonic()
            while time.monotonic() - t3 < timeout:
                if seq != self._pointer_seq or not self.connected:
                    return
                if not self.status.get("state", "").startswith("Idle"):
                    break
                time.sleep(0.1)
            if seq == self._pointer_seq:
                self.pointer_off()

        def guarded():
            try:
                run()
            except Exception as e:   # never leave the dot on after an error
                try:
                    self.pointer_off()
                finally:
                    fail(f"Aiming failed: {e}", force=True)
        threading.Thread(target=guarded, daemon=True).start()

    def pointer_off(self):
        self._pointer_seq += 1
        if self.pointer_active:
            self.pointer_active = False
            if self.connected:
                try:
                    # laser off, and back to G0 (Grbl's power-up default, a
                    # safety measure: a later M3/M4 alone cannot fire)
                    self.send_line("G0 M5 S0")
                except Exception:
                    pass
            self.events.put(("pointer", False))

    # ------------------------------------------------------------- job ---
    @property
    def job_running(self):
        return self._job is not None

    def start_job(self, gcode_lines):
        if not self.connected:
            raise RuntimeError("Not connected.")
        if self.job_running:
            raise RuntimeError("A job is already running.")
        self.pointer_off()
        lines = clean_gcode(gcode_lines)
        self._job = lines
        self._job_idx = 0
        self._job_acked = 0
        self._job_paused = False
        self.last_error = None
        self.events.put(("job", "started"))
        self._job_thread = threading.Thread(target=self._streamer, daemon=True)
        self._job_thread.start()

    def _streamer(self):
        total = len(self._job or [])
        last_report = 0.0
        while self._job is not None and not self._stop.is_set():
            if self._job_paused:
                time.sleep(0.05)
                continue
            if self._job_idx < total:
                line = self._job[self._job_idx]
                if not self.send_line(line, is_job=True):
                    if self._job is None:
                        break
                    continue
                self._job_idx += 1
            else:
                # everything sent: wait for the last acknowledgements and Idle
                with self._cv:
                    self._cv.wait(0.1)
                if self._job_acked >= total and self.status.get("state", "").startswith("Idle"):
                    time.sleep(0.25)
                    if self.status.get("state", "").startswith("Idle"):
                        self._job = None
                        self.events.put(("progress", (total, total)))
                        self.events.put(("job", "done"))
                        return
            now = time.monotonic()
            if now - last_report > 0.2:
                self.events.put(("progress", (self._job_acked, total)))
                last_report = now

    def pause(self):
        """Feed hold (the laser stops with the motion)."""
        return self.realtime(RT_HOLD)

    def resume(self):
        """Cycle start; also continues streaming after an error pause."""
        self._job_paused = False
        return self.realtime(RT_RESUME)

    def _abort_job(self, why):
        self._job = None
        self._job_paused = False
        with self._cv:
            self._cv.notify_all()
        self.events.put(("job", why))

    def stop_job(self, reset=True, notify=True):
        """Stops streaming. With reset, sends a soft reset (laser off, motion stopped)."""
        self._pointer_seq += 1
        self.pointer_active = False
        was = self._job is not None
        self._job = None
        self._job_paused = False
        with self._cv:
            self._cv.notify_all()
        if reset and self.connected:
            # feed hold first: a reset while moving loses the position
            # (ALARM:3); wait for the machine to stop, then reset.
            def _halt():
                self.realtime(RT_HOLD)
                t0 = time.monotonic()
                while time.monotonic() - t0 < 3.0:
                    st = self.status.get("state", "")
                    if st.startswith("Hold:0") or st.startswith("Idle"):
                        break
                    time.sleep(0.05)
                self.realtime(RT_RESET)
                self._reset_counters()
            threading.Thread(target=_halt, daemon=True).start()
        if was and notify:
            self.events.put(("job", "stopped"))

    @property
    def progress(self):
        total = len(self._job) if self._job else 0
        return self._job_acked, total
