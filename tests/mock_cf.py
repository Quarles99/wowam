"""Minimal fake CurseForge API for end-to-end testing wowam."""
import io, json, os, re, struct, sys, threading, zipfile, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
BASE = f"http://127.0.0.1:{PORT}"
RETAIL = 517


def zip_of(folders, evil=False):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for folder, ver in folders:
            z.writestr(f"{folder}/{folder}.toc", f"## Title: {folder}\n## Version: {ver}\n")
            z.writestr(f"{folder}/core.lua", f"-- {folder} {ver}\n")
        z.writestr("README.txt", "root file, should be ignored")
        if evil:
            z.writestr("../escape.txt", "pwned")
    return b.getvalue()


FILES = {
    1001: dict(modId=100, displayName="Details 1.0", releaseType=1, folders=[("Details", "1.0"), ("Details_Streamer", "1.0")], deps=[200]),
    1002: dict(modId=100, displayName="Details 1.1", releaseType=1, folders=[("Details", "1.1")], deps=[200]),
    1003: dict(modId=100, displayName="Details 1.2-beta", releaseType=2, folders=[("Details", "1.2b")], deps=[200]),
    2001: dict(modId=200, displayName="LibDep r5", releaseType=1, folders=[("LibDep", "r5")], deps=[]),
    3001: dict(modId=300, displayName="NoDist 2.0", releaseType=1, folders=[("NoDist", "2.0")], deps=[], nodist=True),
    3002: dict(modId=300, displayName="NoDist 2.1", releaseType=1, folders=[("NoDist", "2.1")], deps=[], nodist=True),
    3003: dict(modId=300, displayName="NoDist 2.1-3-gabc", releaseType=3, folders=[("NoDist", "2.1-3-gabc")], deps=[], nodist=True),
    4001: dict(modId=400, displayName="OldAddon 9.9", releaseType=1, folders=[("OldAddon", "9.9")], deps=[]),
    6001: dict(modId=600, displayName="Questie retail", releaseType=1, folders=[("Questie", "retail")], deps=[]),
    6002: dict(modId=600, displayName="Questie forever", releaseType=1, folders=[("Questie", "forever")], deps=[], flavor=88888),
    5001: dict(modId=500, displayName="Evil 1", releaseType=1, folders=[("Evil", "1")], deps=[], evil=True),
}
MODS = {100: ("Details! Damage Meter", "details"), 200: ("LibDep", "libdep"),
        300: ("NoDist", "nodist"), 400: ("Old Addon", "old-addon"), 500: ("Evil", "evil"), 600: ("Questie", "questie")}
LIVE = {100: [1001], 200: [2001], 300: [3001], 400: [4001], 500: [5001], 600: [6001, 6002]}  # visible files per mod


GH = {"acme/ghaddon": "v1.0", "acme/multizip": "v1.0", "acme/nozip": "v1.0", "acme/ambig": "v1.0", "acme/flavors": "v1.0",
      # wowam's own releases, for the self-update tests
      "acme/selfupd": "v9.9.9", "acme/selfold": "v0.0.1", "acme/badsum": "v9.9.9", "acme/nosum": "v9.9.9"}  # repo -> latest tag
SELF_REPOS = ("acme/selfupd", "acme/selfold", "acme/badsum", "acme/nosum")


def self_exe(repo):
    return b"MZ" + f"new-wowam-exe-{GH[repo]}".encode()


def gh_release(repo):
    tag = GH[repo]
    names = {"acme/ghaddon": [f"GhAddon-{tag}.zip", "release.json"], "acme/multizip": ["A-nolib.zip", "A.zip"],
             "acme/nozip": [], "acme/ambig": ["A-one.zip", "A-two.zip"],
             "acme/flavors": ["Flav.zip", "Flav-classic.zip", "Flav-forever.zip", "Flav-nolib.zip", "release.json"],
             "acme/selfupd": ["wowam.exe", "wowam.exe.sha256"],
             "acme/selfold": ["wowam.exe", "wowam.exe.sha256"], "acme/badsum": ["wowam.exe", "wowam.exe.sha256"],
             "acme/nosum": ["wowam.exe"]}[repo]
    return {"tag_name": tag, "published_at": "2026-11-03T00:00:00Z",
            "assets": [{"name": n, "browser_download_url": f"{BASE}/gh/{repo.split('/')[1]}/{tag}/{n}"} for n in names]}


def png(w, h, rgba):
    """A solid-color PNG (stand-in for the UI textures and addon logos)."""
    raw = b"".join(b"\x00" + bytes(rgba) * w for _ in range(h))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# texture sizes match the real files, since the theme crops them by pixel position
ART_SIZES = {"UI-DialogBox-Border.PNG": (256, 32), "UI-DialogBox-Header.PNG": (256, 64), "UI-RADIOBUTTON.PNG": (64, 16),
             "Common-Input-Border.PNG": (128, 32), "INV_Misc_QuestionMark.PNG": (64, 64)}
ART_HITS = []  # paths requested, so tests can check the art is fetched only once
# logos: 100 PNG, 600 JPEG, 400 a broken link, the rest none
LOGOS = {100: "logo/100.png", 600: "logo/600.jpg", 400: "logo/missing.png"}


def file_obj(fid):
    f = FILES[fid]
    return {"id": fid, "modId": f["modId"], "displayName": f["displayName"], "fileName": f"{fid}.zip",
            "releaseType": f["releaseType"], "fileDate": "2026-11-01T00:00:00Z", "isAvailable": True,
            "downloadUrl": None if f.get("nodist") else f"{BASE}/dl/{fid}.zip",
            "dependencies": [{"modId": d, "relationType": 3} for d in f["deps"]],
            "gameVersions": ["11.2.5"],
            "sortableGameVersions": [{"gameVersionTypeId": f.get("flavor", RETAIL), "gameVersion": "x"}]}


def mod_obj(mid):
    name, slug = MODS[mid]
    return {"id": mid, "gameId": 1, "name": name, "slug": slug, "summary": f"{name} summary",
            "downloadCount": mid * 1000, "allowModDistribution": mid != 300,
            "logo": {"thumbnailUrl": f"{BASE}/{LOGOS[mid]}"} if mid in LOGOS else None, "links": {"websiteUrl": f"https://www.curseforge.com/wow/addons/{slug}"},
            "latestFilesIndexes": [{"fileId": fid, "gameVersionTypeId": FILES[fid].get("flavor", RETAIL), "releaseType": FILES[fid]["releaseType"],
                                    "gameVersion": "11.2.5", "filename": f"{fid}.zip"} for fid in LIVE[mid]]}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, obj, code=200, raw=None, ctype="application/json"):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def authed(self):
        # NOSEARCH: reads everything except /v1/mods/search (403). NOTEXT: like Will's real key, search works
        # only without a text filter (browse), and is 403 once searchFilter or slug is given.
        if self.path.startswith("/v1") and self.headers.get("x-api-key") not in ("TESTKEY", "NOSEARCH", "NOTEXT"):
            self.send({"error": "forbidden"}, 403); return False
        return True

    def do_GET(self):
        if not self.authed(): return
        p, _, qs = self.path.partition("?")
        m = re.fullmatch(r"/repos/(acme/\w+)/releases/latest", p, re.I)  # GitHub ignores case in repo names
        if m:
            if m[1].lower() not in GH:  # a deleted or renamed repo
                return self.send({"message": "Not Found"}, 404)
            return self.send(gh_release(m[1].lower()))
        m = re.fullmatch(r"/gh/(\w+)/([^/]+)/(wowam\.exe(?:\.sha256)?)", p)
        if m:
            repo = "acme/" + m[1]
            if m[3] == "wowam.exe":
                return self.send(None, raw=self_exe(repo), ctype="application/octet-stream")
            import hashlib
            digest = hashlib.sha256(b"something else" if repo == "acme/badsum" else self_exe(repo)).hexdigest()
            return self.send(None, raw=(digest + "  wowam.exe\n").encode(), ctype="text/plain")
        if p.endswith("/release.json"):  # what the BigWigs packager attaches: which zip is for which game
            rel = lambda name, flavor, nolib=False: {"filename": name, "nolib": nolib, "metadata": [{"flavor": flavor}]}
            return self.send({"releases": [rel("Flav.zip", "mainline"), rel("Flav-classic.zip", "classic"),
                                           rel("Flav-forever.zip", "forever"), rel("Flav-nolib.zip", "mainline", True)]})
        m = re.fullmatch(r"/gh/(\w+)/([^/]+)/(.+\.zip)", p)
        if m:  # acme/flavors: the .toc version says which zip it was
            ver = m[3] if m[1] == "flavors" else m[2]
            return self.send(None, raw=zip_of([("Flav" if m[1] == "flavors" else "GhAddon", ver)]), ctype="application/zip")
        m = re.fullmatch(r"/art/(.+)", p)
        if m:
            ART_HITS.append(m[1])
            name = m[1].rsplit("/", 1)[-1]
            if m[1].startswith("Missing/"):
                return self.send({"error": "nf"}, 404)
            w, h = ART_SIZES.get(name, (128, 32) if "Panel-Button" in name else (32, 32))
            return self.send(None, raw=png(w, h, (120, 20, 20, 200)), ctype="image/png")
        if p == "/admin/art_hits":
            return self.send(ART_HITS)
        if p == "/logo/100.png":
            return self.send(None, raw=png(40, 30, (0, 200, 0, 255)), ctype="image/png")
        if p == "/logo/600.jpg":
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.jpg"), "rb") as f:
                return self.send(None, raw=f.read(), ctype="image/jpeg")
        q = dict(kv.split("=", 1) for kv in qs.split("&") if "=" in kv)
        if p == "/v1/games/1/version-types":
            return self.send({"data": [{"id": 517, "name": "WoW Retail", "slug": "wow_retail"},
                                       {"id": 67408, "name": "WoW Classic", "slug": "wow_classic"},
                                       {"id": 88889, "name": "WoW Forever Beta", "slug": "wow_forever_beta"},
                                       {"id": 88888, "name": "WoW Forever", "slug": "wow_forever"}]})
        if p == "/v1/mods/search":
            if self.headers.get("x-api-key") == "NOSEARCH":
                return self.send({"error": "forbidden"}, 403)
            from urllib.parse import unquote_plus
            term = unquote_plus(q.get("searchFilter", "")).lower(); slug = q.get("slug")
            if self.headers.get("x-api-key") == "NOTEXT" and (term or slug):
                return self.send({"error": "forbidden"}, 403)
            if not term and not slug:  # browsing: everything, sorted, paged
                ids = sorted(MODS, key=(lambda i: -i) if q.get("sortField") == "3" else (lambda i: -i * 1000))
                size, idx = int(q.get("pageSize", 50)), int(q.get("index", 0))
                return self.send({"data": [mod_obj(i) for i in ids[idx:idx + size]],
                                  "pagination": {"index": idx, "pageSize": size, "totalCount": len(ids)}})
            hits = [mod_obj(m) for m, (n, s) in MODS.items() if (slug and s == slug) or (term and term in n.lower())]
            return self.send({"data": hits})
        m = re.fullmatch(r"/v1/mods/(\d+)", p)
        if m: return self.send({"data": mod_obj(int(m[1]))})
        m = re.fullmatch(r"/v1/mods/(\d+)/description", p)
        if m:
            name = MODS[int(m[1])][0]
            return self.send({"data": f"<h2>{name}</h2><p>The <b>best</b> addon &amp; more. "
                                      f"<a href=\"https://example.com/guide\">Read the guide</a>.</p>"
                                      f"<script>alert(1)</script><ul><li>Fast</li><li>Small</li></ul>"
                                      f"<p><img src=\"{BASE}/logo/100.png\" alt=\"screenshot\"></p>"
                                      f"<p><img src=\"{BASE}/logo/100.png\" alt=\"small\" width=\"20\" height=\"15\"></p>"})
        m = re.fullmatch(r"/v1/mods/(\d+)/files/(\d+)/changelog", p)
        if m: return self.send({"data": f"<p>Changes in {FILES[int(m[2])]['displayName']}:</p><ul><li>Fixed things</li></ul>"})
        m = re.fullmatch(r"/v1/mods/(\d+)/files", p)
        if m: return self.send({"data": [file_obj(f) for f in LIVE[int(m[1])]]})
        m = re.fullmatch(r"/v1/mods/(\d+)/files/(\d+)/download-url", p)
        if m:
            f = FILES[int(m[2])]
            return self.send({"data": None if f.get("nodist") else f"{BASE}/dl/{m[2]}.zip"})
        m = re.fullmatch(r"/dl/(\d+)\.zip", p)
        if m:
            f = FILES[int(m[1])]
            return self.send(None, raw=zip_of(f["folders"], f.get("evil")), ctype="application/zip")
        self.send({"error": "nf"}, 404)

    def do_POST(self):
        if self.path == "/admin/gh_tag":  # test hook: publish a new GitHub release
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            GH[body["repo"]] = body["tag"]; return self.send({"ok": True})
        if not self.authed(): return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/v1/mods":
            return self.send({"data": [mod_obj(i) for i in body["modIds"] if i in MODS]})
        if self.path == "/v1/mods/files":
            return self.send({"data": [file_obj(i) for i in body["fileIds"] if i in FILES]})
        if self.path == "/v1/mods/featured":  # short lists, available even to keys that can't search
            by_pop = sorted(MODS, key=lambda i: -i)
            return self.send({"data": {"featured": [mod_obj(i) for i in (100, 600)],
                                       "popular": [mod_obj(i) for i in by_pop[:4]],
                                       "recentlyUpdated": [mod_obj(i) for i in by_pop[::-1][:3]]}})
        if self.path == "/admin/publish":  # test hook: make a new file live
            LIVE[body["mod"]].append(body["file"]); return self.send({"ok": True})
        self.send({"error": "nf"}, 404)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
