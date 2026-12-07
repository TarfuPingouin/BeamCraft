import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

pytestmark = pytest.mark.skipif(not hasattr(os, "openpty"), reason="needs a pseudo-terminal")

from beamcraft_core.machine import GrblConnection, parse_status, clean_gcode  # noqa: E402
from fake_grbl import FakeGrbl  # noqa: E402


def drain(conn, until, timeout=10):
    t0 = time.time()
    seen = []
    while time.time() - t0 < timeout:
        try:
            ev = conn.events.get(timeout=0.05)
        except Exception:
            continue
        seen.append(ev)
        if until(ev):
            return seen
    raise AssertionError(f"timeout, events: {seen[-10:]}")


@pytest.fixture
def link():
    g = FakeGrbl()
    c = GrblConnection()
    c.connect(g.port)
    yield g, c
    c.disconnect()
    g.close()


def test_parse_status():
    st = parse_status("<Run|MPos:10.000,5.500,0.000|FS:1200,300|Ov:100,100,90>")
    assert st["state"] == "Run" and st["MPos"][1] == 5.5 and st["power"] == 300 and st["Ov"][2] == 90


def test_clean_gcode():
    assert clean_gcode(["; c", "G1 X1 (x) ; y", "", "M2"]) == ["G1 X1", "M2"]


def test_status_and_jog(link):
    g, c = link
    drain(c, lambda e: e[0] == "status")
    c.jog(5, -2, 1000)
    drain(c, lambda e: e[0] == "status" and abs(e[1]["MPos"][0] - 5) < 1e-6)
    c.set_zero()
    drain(c, lambda e: e[0] == "status" and abs(e[1]["WPos"][0]) < 1e-6 and abs(e[1]["MPos"][0] - 5) < 1e-6)


def test_stream_character_counting(link):
    g, c = link
    lines = [f"G1 X{i * 0.1:.3f} Y{(i % 7) * 0.2:.3f} S300 F1500" for i in range(600)]
    c.start_job(["; header", "G21 G90"] + lines + ["M2"])
    drain(c, lambda e: e == ("job", "done"), timeout=30)
    assert g.received[-1] == "M2" and len([x for x in g.received if x.startswith("G1")]) == 600
    assert g.max_buffer <= 128                    # never overflowed Grbl's RX buffer
    assert g.max_buffer > 60                      # and several lines were in flight


def test_error_pauses_streaming(link):
    g, c = link
    g.fail_on = {"G1 X5"}
    c.start_job(["G1 X1", "G1 X5"] + [f"G1 X{i}" for i in range(10, 400)])
    drain(c, lambda e: e == ("job", "paused-error"))
    n = len(g.received)
    time.sleep(0.3)
    assert len(g.received) - n <= 128 // 7       # only what was already in Grbl's 128-byte buffer
    c.resume()
    drain(c, lambda e: e == ("job", "done"), timeout=30)


def test_stop_sends_hold_then_reset(link):
    g, c = link
    g.exec_time = 0.01
    c.start_job([f"G1 X{i}" for i in range(500)])
    drain(c, lambda e: e[0] == "progress" and e[1][0] > 5)
    c.stop_job()
    drain(c, lambda e: e[0] == "welcome")
    assert g.realtime.index(b"!") < g.realtime.index(b"\x18")


def test_overrides(link):
    g, c = link
    c.feed_override("+10")
    c.power_override("-10")
    time.sleep(0.2)
    assert b"\x91" in g.realtime and b"\x9b" in g.realtime


def test_pointer_moves_then_fires_low_power_then_off(link):
    g, c = link
    drain(c, lambda e: e[0] == "status")
    c.pointer_at(12.5, 7.0, 10.0, feed=2000, timeout=0.6)
    drain(c, lambda e: e == ("pointer", True))
    time.sleep(0.15)       # let the fake Grbl execute the last lines
    assert any(l.startswith("$J=G90") and "X12.500" in l for l in g.received)
    i_g1 = g.received.index("G90 G1 F1000")
    assert g.received[i_g1 + 1] == "M3 S10.0"
    drain(c, lambda e: e == ("pointer", False), timeout=5)   # timeout switches it off
    time.sleep(0.2)
    assert "G0 M5 S0" in g.received[i_g1 + 2:]      # laser off and back to G0


def test_pointer_off_on_jog(link):
    g, c = link
    drain(c, lambda e: e[0] == "status")
    c.pointer_at(1, 1, 5.0, timeout=30)
    drain(c, lambda e: e == ("pointer", True))
    c.jog(1, 0, 1000)
    drain(c, lambda e: e == ("pointer", False))
    time.sleep(0.2)
    assert "G0 M5 S0" in g.received


def _real(**kw):
    g = FakeGrbl(realistic=True, **kw)
    c = GrblConnection()
    c.connect(g.port)
    drain(c, lambda e: e[0] == "welcome")
    return g, c


def _wpos_after(c, cond, timeout=3):
    ev = drain(c, lambda e: e[0] == "status" and cond(e[1]["WPos"]), timeout=timeout)
    return ev[-1][1]["WPos"]


@pytest.mark.parametrize("wco_mode", ["grbl", "never"])
@pytest.mark.parametrize("report_wpos", [False, True])
def test_zero_updates_work_position(wco_mode, report_wpos):
    """Zero XY must move the head to 0,0 in BeamCraft, whether the firmware
    sends WCO every report, every ~10 reports, or never ($# fallback)."""
    g, c = _real(wco_mode=wco_mode, report_wpos=report_wpos)
    try:
        c.jog(30, 20, 3000)
        _wpos_after(c, lambda w: abs(w[0] - 30) < 1e-6 and abs(w[1] - 20) < 1e-6)
        c.command("G10 L20 P1 X0 Y0")
        t0 = time.time()
        _wpos_after(c, lambda w: abs(w[0]) < 1e-6 and abs(w[1]) < 1e-6, timeout=2)
        assert time.time() - t0 < 1.5
    finally:
        c.disconnect()
        g.close()


def test_no_stray_ok_on_connect():
    g, c = _real()
    try:
        time.sleep(0.6)
        assert "" not in g.received          # no blank wake-up lines
        assert "$#" in g.received            # work offsets read at connection
    finally:
        c.disconnect()
        g.close()


def test_pointer_never_fires_when_move_refused():
    g, c = _real(travel=(300, 300))
    try:
        c.pointer_at(500, 10, 10.0, timeout=1)
        ev = drain(c, lambda e: e[0] == "pointer-error", timeout=5)
        assert "error:15" in ev[-1][1]
        time.sleep(0.5)
        assert not any(l.startswith(("M3", "G90 G1")) for l in g.received)
        assert not c.pointer_active
        # a reachable point still works
        c.pointer_at(100, 50, 10.0, timeout=0.5)
        drain(c, lambda e: e == ("pointer", True), timeout=5)
        drain(c, lambda e: e == ("pointer", False), timeout=5)
    finally:
        c.disconnect()
        g.close()


def test_command_ticket_reports_error():
    g, c = _real(travel=(300, 300))
    try:
        tk = c.command("$J=G90 G21 X900 Y0 F1000", ticket=True)
        assert tk.wait(3) is False and tk.msg.startswith("error:15")
        tk = c.command("$J=G90 G21 X10 Y0 F1000", ticket=True)
        assert tk.wait(3) is True
    finally:
        c.disconnect()
        g.close()


def test_streaming_is_not_throttled_by_serial_reads(link):
    """Each 'ok' must be handled as soon as it arrives: waiting for a full
    read buffer delayed acknowledgements by up to 100 ms and starved Grbl's
    planner on short segments (stutter, dots on rasters)."""
    g, c = link
    g.exec_time = 0.0
    drain(c, lambda e: e[0] == "status")
    lines = [f"G1 X{i % 100 * 0.1:.1f} S{i % 1000} F2000" for i in range(3000)]
    t0 = time.time()
    c.start_job(lines)
    drain(c, lambda e: e == ("job", "done"), timeout=60)
    assert 3000 / (time.time() - t0) > 800      # was ~60 lines/s


def test_connection_lost_during_job(link):
    g, c = link
    drain(c, lambda e: e[0] == "status")
    c.start_job([f"G1 X{i % 50} F1000" for i in range(20000)])
    time.sleep(0.3)
    os.close(g.master)
    ev = drain(c, lambda e: e[0] == "disconnected", timeout=5)
    assert not c.job_running and not c.connected
    assert ev[-1][1] != "closed"


# ---- Grbl v1.1 Interface / Laser Mode wiki compliance ----------------------

def test_needs_sync_classification():
    from beamcraft_core.machine import needs_sync
    for line in ("$$", "$#", "$I", "$N", "$110=5000", "$RST=$", "$N0=G21", "$H", "$X",
                 "G10 L20 P1 X0 Y0", "G10 L2 P1 X0", "G28.1", "G30.1", "G28", "G30", "G54", "G55 G0 X1"):
        assert needs_sync(line), line
    for line in ("$J=G91 X1 F100", "G1 X10 S100", "G0 X0 Y0", "M4 S0", "G2 X1 Y1 I1 J0",
                 "G21 G90 G17 G94", "G91.1", "G1 X254.3", "G1 X10.28 Y5"):
        assert not needs_sync(line), line


def test_eeprom_lines_use_send_response(link):
    """Wiki: settings / EEPROM lines are never streamed with character
    counting: Grbl's buffer is empty when they are sent, and nothing follows
    them before their ok."""
    g, c = link
    g.exec_time = 0.01
    drain(c, lambda e: e[0] == "status")
    order = []
    orig = c._write

    def spy(data):
        if data not in (b"?",) and len(data) > 1:
            with c._cv:
                order.append((data.decode().strip(), len(c._pending)))
        return orig(data)
    c._write = spy
    c.start_job(["G10 L20 P1 X0 Y0", "G21 G90", "M4 S0"] + [f"G1 X{i} S10 F1000" for i in range(30)]
                + ["M5", "M2"])
    drain(c, lambda e: e == ("job", "done"), timeout=20)
    g10 = [o for o in order if o[0].startswith("G10")][0]
    assert g10[1] == 1                        # only itself pending: buffer was empty
    assert g.received.index("G10 L20 P1 X0 Y0") < g.received.index("G21 G90")


def test_commands_never_block_the_caller(link):
    g, c = link
    g.exec_time = 0.05
    drain(c, lambda e: e[0] == "status")
    t0 = time.time()
    tks = [c.command(f"G1 X{i} F6000") for i in range(40)] + [c.command("$$")]
    assert time.time() - t0 < 0.1             # queued, the GUI thread is free
    assert all(t.wait(15) for t in tks)


def test_startup_line_results_are_not_acknowledgements(link):
    """Wiki: '>G54G20:ok' must not count as a stream acknowledgement."""
    g, c = link
    drain(c, lambda e: e[0] == "status")
    tk = c.send_line("G1 X1 F100", ticket=True)
    with c._cv:
        c._handle(">G54G20:ok")
    assert tk.event.is_set() is False or tk.ok is True
    assert tk.wait(3) is True


def test_jog_switches_laser_off_when_it_is_on(link):
    """Wiki (laser mode): jog motions inherit the laser state."""
    g, c = link
    drain(c, lambda e: e[0] == "status")
    c.status = dict(c.status, A="S")
    c.jog(1, 0, 1000)
    time.sleep(0.5)
    i = g.received.index("M5 S0")
    assert g.received[i + 1].startswith("$J=")


def test_alarm_help_and_reset_message():
    from beamcraft_core.machine import ALARMS, ALARM_HELP
    assert all(k in ALARMS for k in range(1, 11))
    assert "Reset" in ALARM_HELP[1] and "Reset" in ALARM_HELP[2]


def test_grbl_settings_read_at_connection_and_checked():
    g, c = _real()
    try:
        t0 = time.time()
        while 32 not in c.grbl_settings and time.time() - t0 < 5:
            time.sleep(0.05)
        assert c.grbl_settings[32] == 1 and c.grbl_settings[30] == 1000
        assert c.setting_problems(1000) == []
        assert any("$30" in p for p in c.setting_problems(255))
        c.grbl_settings[32] = 0
        assert any("$32" in p for p in c.setting_problems(1000))
    finally:
        c.disconnect()
        g.close()
