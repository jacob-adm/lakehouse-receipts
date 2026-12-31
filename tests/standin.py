# SPDX-License-Identifier: Apache-2.0
"""Puts a program that stands in for the Databricks CLI where the tool finds it, on every system."""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

WINDOWS = os.name == "nt"
BUILT = {}


def remove(place):
    """Deletes a folder, also with the files that git writes read-only, which Windows does not delete."""
    if WINDOWS:
        for base, _, files in os.walk(place):
            for name in files:
                os.chmod(os.path.join(base, name), 0o600)
    shutil.rmtree(place)


def folder(script):
    """The folder to put on PATH. Windows starts only an .exe, so one is made around the script, as pip does."""
    script = Path(script)
    if not WINDOWS:
        return script.parent
    if script not in BUILT:
        from pip._vendor.distlib.scripts import ScriptMaker
        place = tempfile.mkdtemp()
        atexit.register(shutil.rmtree, place, True)
        maker = ScriptMaker(str(script.parent), place)
        maker.executable = sys.executable
        maker.variants = {""}
        maker.make(script.name)
        BUILT[script] = Path(place)
    return BUILT[script]


def on_console():
    """How to start a command that must be interrupted later."""
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_CONSOLE}
    import signal  # a shell starts background work with interrupts switched off
    return {"preexec_fn": lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)}


CTRL_C = """import ctypes, sys, time
windows = ctypes.windll.kernel32
windows.FreeConsole()
if not windows.AttachConsole(int(sys.argv[1])):
    sys.exit('no console')
windows.SetConsoleCtrlHandler(None, True)
if not windows.GenerateConsoleCtrlEvent(0, 0):
    sys.exit('not sent')
time.sleep(1)
"""


def interrupt(process, name):
    """Windows has no signals between programs: Ctrl-C goes to everything on the console of the process."""
    if WINDOWS:
        subprocess.run([sys.executable, "-c", CTRL_C, str(process.pid)], check=True, timeout=30)
    else:
        process.send_signal(name)
