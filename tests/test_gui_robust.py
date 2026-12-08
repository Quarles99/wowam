"""GUI: a damaged config.json offers a fresh start instead of a crash, a failing callback doesn't stop the
queue pump, and a failed update stays "Update available".

Run from run_tests.sh with config.json already damaged (WOWAM_CONFIG_DIR isolated, mock server up).
Prints "ok" on success, "skip" when Tk has no display."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import wowam  # noqa: E402

try:
    import tkinter as tk
    import wowam_gui
    tk.Tk().destroy()
except Exception as e:  # headless Linux without a display
    print(f"skip ({e})")
    sys.exit(0)

problems = []


def check(name, cond):
    if not cond:
        problems.append(name)


wowam.check_self_update = lambda *a, **k: None
asked = []
wowam_gui.messagebox.askyesno = lambda *a, **k: asked.append(a) or True
apps = []
real_app = wowam_gui.App
wowam_gui.App = lambda root: apps.append(real_app(root))
tk.Tk.mainloop = lambda self, *a: None  # run_gui returns once the window is built
check("run_gui starts", wowam_gui.run_gui() == 0 and apps)
check("it asked before resetting", asked and "corrupt" in str(asked[0]).lower())
check("the damaged file is kept aside", wowam.CONFIG_PATH.with_name("config.corrupt.json").exists())
check("the damaged file no longer blocks loading", not wowam.CONFIG_PATH.exists() or wowam.load_config())

app = apps[0]
root = app.root


def pump(cond, secs=10):
    end = time.time() + secs
    while time.time() < end:
        root.update()
        if cond():
            return True
        time.sleep(0.02)
    return False


for w in root.winfo_children():  # the setup wizard, which opens when nothing is configured
    if isinstance(w, tk.Toplevel):
        w.destroy()
ran = []
app.ui(lambda: 1 / 0)
app.ui(lambda: ran.append(1))
check("a failing callback doesn't stop later ones", pump(lambda: ran))
app.ui(lambda: ran.append(2))
check("the pump keeps running afterwards", pump(lambda: 2 in ran))
check("the failure is logged", "Internal error" in app.logbox.text())

app.cfg["auto_check_minutes"] = "soon"  # a hand-edited config
app._tick_once()
check("a bad auto-check value is ignored", app._auto_minutes() == 0)

app.pending = {"1": {"entry": {"name": "Alpha"}, "blocked": False},
               "2": {"entry": {"name": "Beta"}, "blocked": False},
               "3": {"entry": {"name": "Gamma"}, "blocked": True}}
app._after_update(None, auto=True, result=(1, ["Beta: Failed to install files"]))
check("a failed update stays pending, a done one clears, a manual one stays", set(app.pending) == {"2", "3"})

root.destroy()
print("ok" if not problems else "FAIL: " + "; ".join(problems))
