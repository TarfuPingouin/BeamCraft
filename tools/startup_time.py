"""Measures how long BeamCraft takes to show its window.

    python tools/startup_time.py dist/BeamCraft/BeamCraft.exe
    python tools/startup_time.py python beamcraft.py
"""
import os
import subprocess
import sys
import tempfile
import time


def measure(cmd, runs=3):
    out = []
    for _ in range(runs):
        fd, probe = tempfile.mkstemp()
        os.close(fd)
        os.remove(probe)
        env = dict(os.environ, BEAMCRAFT_STARTUP_PROBE=probe)
        t0 = time.time()
        p = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while not os.path.exists(probe) and time.time() - t0 < 120:
            time.sleep(0.02)
        time.sleep(0.05)
        try:
            out.append(float(open(probe).read()) - t0)
        except (OSError, ValueError):
            out.append(float("nan"))
        p.kill()
        p.wait()
        if os.path.exists(probe):
            os.remove(probe)
    return out


if __name__ == "__main__":
    r = measure(sys.argv[1:])
    print("window ready after: " + ", ".join(f"{x:.2f} s" for x in r))
