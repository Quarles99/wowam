"""GUI: own window icon, condensed toolbar (menus), disable/enable from the list. Prints "ok" / "skip"."""
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import wowam  # noqa: E402
import wowam_art  # noqa: E402

try:
    import tkinter as tk
    import wowam_gui
    root = tk.Tk()
except Exception as e:
    print(f"skip ({e})")
    sys.exit(0)

problems = []


def check(name, cond):
    if not cond:
        problems.append(name)


# the icon file is real and matches the generated one
ico = Path(__file__).resolve().parent.parent / "wowam.ico"
data = ico.read_bytes()
check("wowam.ico has several sizes", data[:4] == b"\0\0\1\0" and int.from_bytes(data[4:6], "little") >= 5)
check("icon draws", wowam_art.app_icon(32).bbox() is not None)

base = Path(tempfile.mkdtemp())
addons = base / "_retail_" / "Interface" / "AddOns"
(addons / "Alpha").mkdir(parents=True)
(addons / "Alpha" / "Alpha.toc").write_text("## Title: Alpha\n")
wowam.check_self_update = lambda *a, **k: None
cfg = {"api_key": "x", "addons_dir": str(addons), "flavor": "retail", "theme": "light"}
wowam.load_config = lambda: dict(cfg)
wowam_gui.App.setup = lambda self: None
wowam_gui.App.check = lambda self: None
app = wowam_gui.App(root)
root.update()
check("window has our icon", getattr(app, "app_icon", None) is not None)
check("every toolbar action is an icon button", len(app.tool) == 12 and all(
    b.cget("text") == "" and str(b.cget("image")) for b in app.tool.values()))
check("no toolbar menus", not [w for w in app.bar.winfo_children() if w.winfo_class() == "TMenubutton"])
check("tooltips name the action", app.tool_text["update"] == "Update Selected" and app.tool_text["check"])
check("right-click menu kept", app.addon_menu.index("end") >= 5)
tip = [t for t in app.tips if t.widget is app.tool["remove"]][0]
tip._show(); root.update()
check("tooltip shows on hover", tip.win is not None and tip.win.winfo_exists())
tip._hide()
check("every icon draws", all(wowam_art.toolbar_icon(n, (255, 255, 255)).bbox() for n in wowam_art.ICON_SHAPES))

app.mgr.installed["1"] = {"name": "Alpha", "folders": ["Alpha"], "file_id": 1, "version": "1"}
app.mgr.save_state()
app.refresh_list()
app.tree.selection_set("1")
app._refresh_addon_menu()
check("toolbar offers Disable", app.tool_text["toggle"] == "Disable" and app.tool_icon["toggle"] == "disable")
check("menu offers Disable", app.addon_menu.entrycget(3, "label") == "Disable")
app.tool["toggle"].invoke()
end = time.time() + 10
while time.time() < end and not (app.mgr.installed["1"].get("disabled") and not app.busy):
    root.update(); time.sleep(0.02)
root.update()
check("disabled on disk", not (addons / "Alpha").exists() and (base / "_retail_/Interface/wowam-disabled/1/Alpha").is_dir())
check("row says Disabled", app.tree.set("1", "status") == "Disabled")
app._refresh_addon_menu()
check("toolbar now offers Enable", app.tool_text["toggle"] == "Enable" and app.tool_icon["toggle"] == "enable")
check("toolbar now offers Enable", app.tool_text["toggle"] == "Enable" and app.tool_icon["toggle"] == "enable")
check("menu now offers Enable", app.addon_menu.entrycget(3, "label") == "Enable")
app.toggle_enabled()
end = time.time() + 10
while time.time() < end and (app.mgr.installed["1"].get("disabled") or app.busy):
    root.update(); time.sleep(0.02)
check("enabled again", (addons / "Alpha" / "Alpha.toc").exists())
print("FAIL: " + "; ".join(problems) if problems else "ok")
sys.exit(1 if problems else 0)
