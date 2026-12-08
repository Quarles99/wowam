"""Locked folders (WoW has a file open): remove and replace must change everything or nothing. No network."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wowam

problems = []


def check(name, cond):
    if not cond:
        problems.append(name)


def make(root: Path, name: str, text: str):
    (root / name).mkdir(parents=True)
    (root / name / f"{name}.toc").write_text(text)


base = Path(tempfile.mkdtemp())
addons = base / "_retail_" / "Interface" / "AddOns"
addons.mkdir(parents=True)
m = wowam.Manager({"api_key": "x", "addons_dir": str(addons), "flavor": "retail"}, log=lambda *_: None)
for f in ("Alpha", "Alpha_Options", "Beta"):
    make(addons, f, "old")
m.installed["1"] = {"name": "Alpha", "slug": "alpha", "folders": ["Alpha", "Alpha_Options"]}
m.installed["gh:acme/beta"] = {"name": "Beta", "slug": "beta", "folders": ["Beta"], "source": "github"}
m.save_state()

real_rename = os.rename
locked = {"name": None}


def flaky(src, dst, *a, **k):
    if Path(src).name == locked["name"] and Path(src).parent == addons:
        raise PermissionError(32, "The process cannot access the file because it is being used by another process")
    return real_rename(src, dst, *a, **k)


os.rename = flaky
try:
    # --- remove: the second folder is locked
    locked["name"] = "Alpha_Options"
    try:
        m.remove("1")
        check("remove should have failed", False)
    except wowam.WowamError as e:
        check("remove explains what to do", "Close WoW" in str(e))
    check("failed remove leaves every folder", all((addons / f / f"{f}.toc").exists() for f in ("Alpha", "Alpha_Options")))
    check("failed remove keeps tracking the addon", "1" in m.installed)
    check("failed remove leaves no temp folder", not [p for p in addons.parent.iterdir() if p.name.startswith(".wowam-")])

    # --- replace: a hand-installed zip takes over Beta's folder, but the folder is locked
    locked["name"] = "Beta"
    staging = Path(tempfile.mkdtemp(prefix=".wowam-", dir=addons.parent))
    make(staging, "Beta", "new")
    try:
        m._commit({"id": 2, "name": "Beta CF"}, staging, ["Beta"])
        check("replace should have failed", False)
    except wowam.WowamError:
        pass
    check("failed replace leaves the old folder", (addons / "Beta" / "Beta.toc").read_text() == "old")
    check("failed replace keeps the other addon's entry",
          m.installed.get("gh:acme/beta", {}).get("folders") == ["Beta"] and "2" not in m.installed)
finally:
    os.rename = real_rename

m.remove("1")
check("remove works once nothing is locked", not (addons / "Alpha").exists() and not (addons / "Alpha_Options").exists()
      and "1" not in m.installed)
check("remove leaves no temp folder", not [p for p in addons.parent.iterdir() if p.name.startswith(".wowam-")])
print("ok" if not problems else "FAIL: " + "; ".join(problems))
