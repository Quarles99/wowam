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

# --- a failed swap keeps the backup of the version before
import shutil
import time

make(addons, "Keep", "v2")
backup = addons.parent / "wowam-backup" / "7"
make(backup, "Keep", "v1")
staging = Path(tempfile.mkdtemp(prefix=".wowam-", dir=addons.parent))
make(staging, "Keep", "v3")
locked["name"] = "Keep"
os.rename = flaky
try:
    try:
        m._swap_in("7", staging, ["Keep"], ["Keep"])
        check("swap should have failed", False)
    except wowam.WowamError:
        pass
finally:
    os.rename = real_rename
check("failed swap keeps the live version", (addons / "Keep" / "Keep.toc").read_text() == "v2")
check("failed swap keeps the older backup", (backup / "Keep" / "Keep.toc").read_text() == "v1"
      and not backup.with_name("7.prev").exists())
staging = Path(tempfile.mkdtemp(prefix=".wowam-", dir=addons.parent))
make(staging, "Keep", "v3")
m._swap_in("7", staging, ["Keep"], ["Keep"])
check("a good swap backs up the replaced version", (backup / "Keep" / "Keep.toc").read_text() == "v2"
      and (addons / "Keep" / "Keep.toc").read_text() == "v3" and not backup.with_name("7.prev").exists())

# --- two wowams on one AddOns folder (the scheduled updater and the GUI)
cfg = {"api_key": "x", "addons_dir": str(addons), "flavor": "retail"}
other = wowam.Manager(cfg, log=lambda *_: None)
other.installed["9"] = {"name": "Nine", "slug": "nine", "folders": ["Keep"], "pinned": False}
other.save_state()
m.installed["gh:acme/beta"]["pinned"] = False
m.set_pinned("gh:acme/beta", True)   # m last read the file before "other" wrote it
fresh = wowam.Manager(cfg, log=lambda *_: None)
check("a second wowam's changes aren't overwritten", "9" in fresh.installed and fresh.installed["gh:acme/beta"]["pinned"])
check("...and are picked up", "9" in m.installed)

lock = addons.parent / "wowam.lock"
lock.write_text("123")
m.LOCK_WAIT = 0.6
try:
    m.remove("9")
    check("a locked folder should refuse changes", False)
except wowam.WowamError as e:
    check("the lock is explained", "Another wowam" in str(e))
check("nothing was removed while locked", "9" in m.installed and (addons / "Keep").exists())
old = time.time() - 3600
os.utime(lock, (old, old))
m.remove("9")
check("an abandoned lock is taken over", "9" not in m.installed and not lock.exists())

stale = addons.parent / ".wowam-dead"
stale.mkdir()
os.utime(stale, (old, old))
newer = addons.parent / ".wowam-live"
newer.mkdir()
wowam.Manager(cfg, log=lambda *_: None)
check("old staging folders are cleaned up, recent ones left", not stale.exists() and newer.exists())
shutil.rmtree(newer)

print("ok" if not problems else "FAIL: " + "; ".join(problems))
