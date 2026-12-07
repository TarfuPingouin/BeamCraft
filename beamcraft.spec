# PyInstaller build of BeamCraft.
#
#     pyinstaller --noconfirm beamcraft.spec
#
# Result: dist/BeamCraft/BeamCraft.exe (keep the whole dist/BeamCraft folder:
# the .exe needs the _internal folder next to it).
#
# "One folder" build on purpose: a one-file .exe unpacks all its libraries to
# a temporary folder at every launch (and Windows Defender scans them each
# time), which made BeamCraft slower to start with every new library.

import os

block_cipher = None
ROOT = os.path.abspath(SPECPATH)

ICONS = ["icone.ico", "logo_wht.png", "flipH.png", "flipV.png", "rotateCW.png",
         "rotateCCW.png", "home.png", "aim.png", "pause.png", "play.png", "stop.png"]

datas = [(os.path.join(ROOT, f), ".") for f in ICONS if os.path.exists(os.path.join(ROOT, f))]
datas.append((os.path.join(ROOT, "beamcraft_ui", "themes"), os.path.join("beamcraft_ui", "themes")))

a = Analysis(
    [os.path.join(ROOT, "beamcraft.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=["fontTools.varLib.instancer", "PIL._tkinter_finder"],
    hookspath=[],
    runtime_hooks=[],
    # never used by BeamCraft; excluded in case they are installed in the
    # Python used for the build (svgpathtools used to pull SciPy, ~70 MB)
    excludes=["scipy", "svgpathtools", "matplotlib", "pandas", "IPython", "pytest",
              "tkinter.test", "unittest", "pydoc_data", "lib2to3"],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="BeamCraft",
    icon=os.path.join(ROOT, "icone.ico"),
    console=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.zipped_data, a.datas, name="BeamCraft", upx=False)
