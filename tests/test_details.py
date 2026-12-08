"""Addon details (stdlib only): the description/changelog endpoints against the mock, the HTML-to-runs parser,
and the Downloads-folder watcher. run_tests.sh starts the mock server and sets WOWAM_API_BASE."""
import os
import sys
import tempfile
import time
from pathlib import Path

if not os.environ.get("WOWAM_API_BASE", "").startswith("http://127.0.0.1"):
    sys.exit("refusing to run without the local mock server (WOWAM_API_BASE)")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wowam

problems = []


def check(name, cond):
    if not cond:
        problems.append(name)


# --- parser
html = ('<h2>About &amp; more</h2><p>Hello   <b>bold</b> and <a href="https://x.com/a">a link</a>.</p>'
        '<script>evil()</script><style>p{}</style><ul><li>one</li><li>two<ul><li>nested</li></ul></li></ul>'
        '<ol><li>first</li><li>second</li></ol><p><img src="//media.forgecdn.net/x.png" alt="shot"></p>'
        '<p><a href="javascript:alert(1)">bad</a> <img src="data:image/png;base64,AAAA"></p>'
        '<pre>code\n  indented</pre><p>end<br>line2</p>')
runs = wowam.description_runs(html)
text = wowam.description_text(html)
check("headings and entities", runs[0] == ("text", "About & more", ("h2",), None))
check("bold keeps its words, spaces stay plain", ("text", "bold", ("b",), None) in runs)
check("links keep their url", ("text", "a link", (), "https://x.com/a") in runs)
check("scripts and styles dropped", "evil" not in text and "p{}" not in text)
check("bullets and nesting", "• one\n• two\n    • nested" in text)
check("numbered lists", "1. first\n2. second" in text)
check("protocol-relative image made https", ("img", "https://media.forgecdn.net/x.png", "shot", None, (None, None)) in runs)
sizes = {r[2]: r[4] for r in wowam.description_runs(
    '<img src="https://x/a.png" alt="attr" width="300" height="200">'
    '<img src="https://x/b.png" alt="css" width="900" style="width: 50%; height:auto">'
    '<img src="https://x/c.png" alt="max" style="max-width:240px">'
    '<img src="https://x/d.png" alt="em" style="width:10em">'
    '<img src="https://x/e.png" alt="junk" width="auto" height="-5">') if r[0] == "img"}
check("image size from width/height attributes", sizes["attr"] == (300, 200))
check("style wins over attributes; percent kept", sizes["css"] == ("50%", None))
check("max-width counts as the width", sizes["max"] == (240, None))
check("em converted to pixels", sizes["em"] == (160, None))
check("unusable sizes ignored", sizes["junk"] == (None, None))
import wowam_gui  # noqa: E402  (only its pure helper; no window is opened)
fit = lambda *a: (lambda z, s: z / s)(*wowam_gui.image_scale(*a))
check("no size: shown as it is when it fits", wowam_gui.image_scale(400, 300, None, 680) == (1, 1))
check("too wide: shrunk to the text width", 0.60 < fit(1000, 500, None, 680) <= 0.68)
check("page's width honoured", 0.45 < fit(600, 400, (300, None), 680) <= 0.5)
check("height alone works too", 0.2 < fit(600, 400, (None, 100), 680) <= 0.25)
check("percent is of the text width", 0.3 < fit(1000, 500, ("50%", None), 680) <= 0.34)
check("never enlarged", wowam_gui.image_scale(100, 100, (400, None), 680) == (1, 1))
check("javascript: links and data: images dropped",
      all(r[3] is None for r in runs if r[0] == "text" and "bad" in r[1]) and
      not any(r[0] == "img" and r[1].startswith("data:") for r in runs))
check("pre keeps its layout", "code\n  indented" in text)
check("br breaks a line", text.endswith("end\nline2"))
check("no blank lines at the top", not text.startswith("\n"))
check("relative links resolve against the base",
      wowam.description_runs('<a href="/wow/addons/x">x</a>', base="https://www.curseforge.com/")[0][3]
      == "https://www.curseforge.com/wow/addons/x")
check("broken markup doesn't raise", isinstance(wowam.description_text("<p><b>unclosed <i>tags"), str))
check("empty description", wowam.description_runs("") == [])

# --- API
cf = wowam.CurseForge("TESTKEY")
d = cf.description(100)
check("description endpoint", "<h2>Details! Damage Meter</h2>" in d)
check("changelog endpoint", "Changes in NoDist 2.0" in cf.changelog(300, 3001))
try:
    addons = Path(tempfile.mkdtemp()) / "Interface" / "AddOns"
    addons.mkdir(parents=True)
    wowam.Manager({"addons_dir": str(addons), "api_key": "TESTKEY", "flavor": "retail"},
                  log=lambda *_: None).install("nodist")
    check("blocked install raises ManualDownload", False)
except wowam.ManualDownload as e:
    check("ManualDownload carries the mod and file", e.mod["id"] == 300 and e.file["fileName"].endswith(".zip"))

# --- downloads folder
dl = Path(tempfile.mkdtemp())
os.environ["WOWAM_DOWNLOADS_DIR"] = str(dl)
check("downloads dir override", wowam.downloads_dir() == dl)
del os.environ["WOWAM_DOWNLOADS_DIR"]
check("downloads dir from config", wowam.downloads_dir({"downloads_dir": str(dl)}) == dl)

(dl / "old.zip").write_bytes(b"old")      # was there before: never offered
w = wowam.DownloadWatch(dl, ttl=60)
check("idle watch polls nothing", w.poll() == [] and not w.active)
now = time.time()
w.expect("300", "NoDist", ["3002.zip"], now=now)
check("watch is active", w.active)
check("nothing new yet", w.poll(now) == [])
(dl / "3002.zip.part").write_bytes(b"partial")
(dl / "3002 (1).zip").write_bytes(b"")     # Firefox's empty placeholder while downloading
check("in-progress download is not offered", w.poll(now) == [] and w.poll(now) == [])
(dl / "3002.zip.part").unlink()
(dl / "3002 (1).zip").write_bytes(b"PK done")
check("first sight of a finished zip waits for a second look", w.poll(now) == [])
got = w.poll(now)
check("finished zip matched to its addon (browser's (1) suffix ignored)", got == [(dl / "3002 (1).zip", "300")])
check("matched watch ends", not w.active)
check("nothing offered twice", w.poll(now) == [])

w.expect("400", "Old", [], now=now)
(dl / "mystery.zip").write_bytes(b"PK?")
w.poll(now)
check("unmatched zip offered without a key", w.poll(now) == [(dl / "mystery.zip", None)])
check("unmatched zip doesn't end the watch", w.active)
check("watch expires", w.poll(now + 61) == [] and not w.active)

# --- the watched folder can change while waiting (Settings)
dl2 = Path(tempfile.mkdtemp())
(dl2 / "already.zip").write_bytes(b"PK old")
w.expect("300", "NoDist", ["3003.zip"], now=now)
w.move(dl2)
check("moved watch keeps waiting", w.active and w.folder == dl2)
(dl / "3003.zip").write_bytes(b"PK wrong folder")
(dl2 / "3003.zip").write_bytes(b"PK right folder")
w.poll(now)
check("moved watch finds the zip in the new folder only", w.poll(now) == [(dl2 / "3003.zip", "300")])
check("unusable configured folder falls back", wowam.downloads_dir({"downloads_dir": str(dl / "missing")}) != dl / "missing")

print("ok" if not problems else "FAIL: " + "; ".join(problems))
