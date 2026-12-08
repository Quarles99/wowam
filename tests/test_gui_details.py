"""GUI: the in-app Details window shows the API description (links, images, changelog), offers the right action,
and a manual-download addon's zip is installed once it lands in the Downloads folder.

Run from run_tests.sh (mock server up, WOWAM_CONFIG_DIR isolated, Details installed, NoDist installed at an old
version with a newer file published). Prints "ok" on success, "skip" when Tk has no display."""
import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DL = Path(tempfile.mkdtemp())
os.environ["WOWAM_DOWNLOADS_DIR"] = str(DL)
import wowam  # noqa: E402

try:
    import tkinter as tk
    import wowam_gui
    root = tk.Tk()
except Exception as e:  # headless Linux without a display
    print(f"skip ({e})")
    sys.exit(0)

wowam.check_self_update = lambda *a, **k: None  # no network beyond the mock
opened = []
wowam_gui.webbrowser.open = lambda url, *a, **k: opened.append(url)
app = wowam_gui.App(root)
problems = []


def check(name, cond):
    if not cond:
        problems.append(name)


def pump(cond, secs=20):
    end = time.time() + secs
    while time.time() < end:
        root.update()
        if cond():
            return True
        time.sleep(0.02)
    return False


pump(lambda: not app.busy and app.pending)
check("manual update pending at start", app.pending.get("300", {}).get("blocked"))

d = app.open_details("100")
check("details load", pump(lambda: d.mod is not None and "best" in d.text.get("1.0", "end")))
body = d.text.get("1.0", "end")
check("description text shown, script dropped", "Details! Damage Meter" in body and "alert" not in body)
check("links are clickable tags", "https://example.com/guide" in d.links.values())
check("description image shown", pump(lambda: d.photos))
check("an image keeps the size the page gave it", pump(lambda: sorted(p.width() for p in d.photos) == [20, 40]))
check("same addon reuses its window", app.open_details("100") is d)
d.show("changelog")
check("changelog shown", pump(lambda: "Changes in" in d.text.get("1.0", "end")))
check("installed and current: no action", str(d.action.cget("text")) in ("Up to date", "Update"))

q = app.open_details("600", {"id": 600, "name": "Questie"})
check("not installed: Install", pump(lambda: str(q.action.cget("text")) == "Install"))

n = app.open_details("300")
check("blocked addon offers the CurseForge download",
      pump(lambda: str(n.action.cget("text")) == "Download on CurseForge"))
n.do_action()
check("opens the exact file's page", opened and opened[-1].endswith("/nodist/files/3002"))
check("waits in the Downloads folder", app.dl_watch and app.dl_watch.active and app.dl_watch.folder == DL)

with zipfile.ZipFile(DL / "3002.zip", "w") as z:  # what the browser saves
    z.writestr("NoDist/NoDist.toc", "## Title: NoDist\n## Version: 2.1\n## X-Curse-Project-ID: 300\n")
    z.writestr("NoDist/core.lua", "-- 2.1\n")
check("downloaded zip installed automatically",
      pump(lambda: app.mgr.installed.get("300", {}).get("file_id") == 3002 and not app.busy, 30))
check("zip removed after installing", pump(lambda: not (DL / "3002.zip").exists()))
check("update no longer pending", "300" not in app.pending)
check("details window follows", pump(lambda: str(n.action.cget("text")) == "Up to date"))
check("watch finished", not app.dl_watch.active)

# --- Settings: the watched folder is the user's choice
errors = []
wowam_gui.messagebox.showerror = lambda *a, **k: errors.append(a)
s = app.open_settings()
check("settings show the folder in use", Path(s.vars["downloads_dir"].get()) == DL)
s.vars["downloads_dir"].set(str(DL / "nope"))
s.save()
check("missing folder refused", errors and s.winfo_exists() and app.cfg.get("downloads_dir", "") == "")
s.vars["downloads_dir"].set(str(DL))
s.save()
pump(lambda: not app.busy)
check("the system's folder is saved as automatic", wowam.load_config().get("downloads_dir") == "")

del os.environ["WOWAM_DOWNLOADS_DIR"]  # from here the config decides (it is always set to a temp folder below)
DL2, DL3 = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
s = app.open_settings()
s.vars["downloads_dir"].set(str(DL2))
s.save()
pump(lambda: not app.busy)
check("chosen folder saved", Path(wowam.load_config().get("downloads_dir") or ".") == DL2)
app.watch_download("300", "NoDist", ["3009.zip"])
check("watch uses the chosen folder", app.dl_watch.active and app.dl_watch.folder == DL2)
s = app.open_settings()
check("settings show the chosen folder", Path(s.vars["downloads_dir"].get()) == DL2)
s.vars["downloads_dir"].set(str(DL3))
s.save()
pump(lambda: not app.busy)
check("a running watch follows the setting", app.dl_watch.active and app.dl_watch.folder == DL3)
app.dl_watch.cancel("300")
check("Settings saves only what was changed (not the key from WOWAM_API_KEY)",
      os.environ.get("WOWAM_API_KEY") and os.environ["WOWAM_API_KEY"] not in wowam.CONFIG_PATH.read_text(encoding="utf-8"))
infos = []
wowam_gui.messagebox.showinfo = lambda *a, **k: infos.append(a)
s = app.open_settings()
app.busy = True
s.save()
app.busy = False
check("Settings can't be saved under a running task", infos and s.winfo_exists())
s.destroy()

app.apply_theme(force=True)  # restyling with details windows open must not fail
root.destroy()
print("ok" if not problems else "FAIL: " + "; ".join(problems))
