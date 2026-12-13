#!/usr/bin/env python3
"""
wowam — World of Warcraft addon manager backed by the official CurseForge API.

Pure Python standard library (3.8+). No pip installs required.

Quick start:
    python wowam.py config --api-key YOUR_KEY          # from console.curseforge.com
    python wowam.py detect                             # find your AddOns folder(s)
    python wowam.py config --addons-dir "/path/to/_retail_/Interface/AddOns"
    python wowam.py scan                               # adopt addons you already have
    python wowam.py install details                    # by slug, id, or CurseForge URL
    python wowam.py update                             # update everything
    python wowam.py schedule --every 60                # auto-update every 60 min
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import functools
import glob
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from html.parser import HTMLParser
from pathlib import Path

__version__ = "1.8.0"

API_BASE = os.environ.get("WOWAM_API_BASE", "https://api.curseforge.com").rstrip("/")
WOW_GAME_ID = 1
USER_AGENT = f"wowam/{__version__}"

# CurseForge gameVersionTypeIds. "retail" (517) is stable; for anything else run
# `wowam flavors` to list the live IDs from the API, and pass the number.
FLAVOR_ALIASES = {"retail": 517, "mainline": 517, "classic": 67408, "classic_era": 67408, "era": 67408}
# Install-folder name -> flavor name, used to infer the flavor from the AddOns path.
# Flavors not in FLAVOR_ALIASES (e.g. "forever") are looked up live via the API.
FOLDER_FLAVORS = {"_retail_": "retail", "_forever_": "forever", "_forever_beta_": "forever beta",
                  "_classic_era_": "classic", "_classic_era_ptr_": "classic", "_ptr_": "retail", "_xptr_": "retail",
                  "_beta_": "retail"}
# wowam flavor name -> the flavor name the BigWigs packager writes into a GitHub release's release.json
PACKAGER_FLAVORS = {"retail": "mainline", "mainline": "mainline", "classic": "classic", "classic_era": "classic",
                    "era": "classic"}


def flavor_from_path(addons_dir) -> str | None:
    for part in Path(addons_dir).parts:
        if part.lower() in FOLDER_FLAVORS:
            return FOLDER_FLAVORS[part.lower()]
    return None
CHANNELS = {"release": 1, "beta": 2, "alpha": 3}
RELEASE_NAMES = {1: "release", 2: "beta", 3: "alpha"}
REQUIRED_DEPENDENCY = 3
BROWSE_SORTS = {"popular": 2, "updated": 3, "downloads": 6}  # CurseForge ModsSearchSortField values


class WowamError(Exception):
    pass


class SearchForbidden(WowamError):
    """CurseForge refused /mods/search for this API key (some keys can read mods but not search)."""


class ManualDownload(WowamError):
    """The author disabled third-party downloads; the user has to fetch the zip themselves.
    `mod` and `file` are the CurseForge records involved (when known), so a GUI can watch for the zip."""

    def __init__(self, msg: str, mod: dict | None = None, file: dict | None = None):
        super().__init__(msg)
        self.mod, self.file = mod, file


GITHUB_API = os.environ.get("WOWAM_GITHUB_API", "https://api.github.com").rstrip("/")
# What a request can raise besides an HTTP status: URLError and socket timeouts are OSErrors; a connection
# dropped mid-reply is an http.client exception.
_NET_ERRORS = (OSError, http.client.HTTPException)


def _github_latest(repo: str) -> dict:
    """Latest non-prerelease GitHub release for 'owner/repo'. GITHUB_TOKEN (optional) raises the rate limit."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    req = urllib.request.Request(f"{GITHUB_API}/repos/{repo}/releases/latest", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise WowamError(f"{repo}: no GitHub releases found (the author may distribute elsewhere).")
        if e.code in (403, 429):
            raise WowamError("GitHub rate limit hit; try again later or set GITHUB_TOKEN.")
        raise WowamError(f"GitHub API error {e.code} for {repo}")
    except _NET_ERRORS as e:  # no connection, a dropped one, a timeout
        raise WowamError(f"Network error talking to GitHub: {getattr(e, 'reason', None) or e}")
    except ValueError:  # not JSON: a sign-in page or proxy answered instead
        raise WowamError("GitHub sent a reply that isn't its API's (is a sign-in page or proxy in the way?).")


def _move_dir(src: Path, dst: Path) -> None:
    """Move a folder with an atomic rename, so it either fully moves or doesn't move at all.
    (shutil.move falls back to copy-then-delete when a rename is refused, e.g. because WoW has a file
    open on Windows, and that can leave the source half-deleted.) Only a cross-device move may copy."""
    try:
        os.rename(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        shutil.move(str(src), str(dst))


def _version_in(version: str, text: str) -> bool:
    """True if `version` appears in `text` as a whole token (so '2.1' doesn't match '2.10')."""
    version = (version or "").strip().lstrip("vV")
    return bool(version) and bool(re.search(rf"(?<![\w.]){re.escape(version)}(?![\w.])", text or "", re.I))


# --------------------------------------------------------------------------- config

def config_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    d = Path(os.environ["WOWAM_CONFIG_DIR"]) if os.environ.get("WOWAM_CONFIG_DIR") else base / "wowam"
    d.mkdir(parents=True, exist_ok=True)
    return d


CONFIG_PATH = config_dir() / "config.json"
DEFAULT_CONFIG = {
    "api_key": "",
    "addons_dir": "",
    "flavor": "auto",  # auto = infer from the AddOns path (_retail_, _forever_, ...)
    "channel": "release",
    "install_dependencies": True,
    "auto_check_minutes": 60,
    "auto_update": False,
    "theme": "warcraft",  # GUI look: warcraft (classic WoW UI art), or plain auto (follow the OS), light or dark
    "check_for_updates": True,  # once a day, look for a newer wowam on GitHub (the GUI offers a one-click update)
    "downloads_dir": "",  # folder watched for hand-downloaded zips; empty = the system's Downloads folder
}
THEMES = ("warcraft", "auto", "light", "dark")


def system_prefers_dark() -> bool:
    """Best-effort check of whether the OS asks for dark apps. Never raises; False when unsure."""
    try:
        if os.name == "nt":
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
        if sys.platform == "darwin":
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                               capture_output=True, text=True, timeout=3)
            return r.stdout.strip().lower() == "dark"
        if "dark" in os.environ.get("GTK_THEME", "").lower():
            return True
        if shutil.which("gsettings"):
            for key in ("color-scheme", "gtk-theme"):
                r = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", key],
                                   capture_output=True, text=True, timeout=3)
                if "dark" in r.stdout.lower():  # 'prefer-dark' or e.g. 'Adwaita-dark'
                    return True
        kde = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "kdeglobals"
        if kde.is_file():  # KDE Plasma (e.g. Bazzite KDE): ColorScheme=BreezeDark
            m = re.search(r"^ColorScheme\s*=\s*(.+)$", kde.read_text(errors="replace"), re.M)
            return bool(m and "dark" in m.group(1).lower())
    except Exception:
        pass
    return False


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))  # -sig: tolerate editors' BOM
        except (ValueError, OSError) as e:  # bad JSON, bad UTF-8, unreadable
            raise WowamError(f"Config file is corrupt ({CONFIG_PATH}): {e}")
        if not isinstance(raw, dict):
            raise WowamError(f"Config file is corrupt ({CONFIG_PATH}): it should hold one {{...}} object.")
        cfg.update(raw)
    if os.environ.get("WOWAM_API_KEY"):
        cfg["api_key"] = os.environ["WOWAM_API_KEY"]
    return cfg


def save_config(cfg: dict) -> None:
    _atomic_write_json(CONFIG_PATH, cfg)
    try:
        os.chmod(CONFIG_PATH, 0o600)  # holds the API key
    except OSError:
        pass


def _atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- AddOns detection

_INVISIBLE = dict.fromkeys(map(ord, "​‌‍‎‏⁠﻿ "))  # zero-width/BOM/nbsp
_KEY_HELP = ("Create one at console.curseforge.com, under API keys. It starts with $2a$10$ and is 60 characters long.")


def clean_api_key(raw: str) -> str:
    """Undo what copy/paste does to a key: invisible characters, surrounding spaces and a pair of quotes."""
    key = (raw or "").translate(_INVISIBLE).strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in "'\"" or key[:1] + key[-1:] in ("‘’", "“”"):
        key = key[1:-1].strip()
    return key


def key_problem(key: str) -> str | None:
    """Plain-language guess at why a key can't work, judged only by its shape (never sent anywhere).
    None when it looks like a normal Core API key, so the cause must be something else (e.g. not approved yet)."""
    if not key:
        return "No key was entered."
    if key.startswith("cfc_pat_"):
        return f"That's a personal access token (it starts with cfc_pat_), not a Core API key. {_KEY_HELP}"
    if re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", key):
        return f"That looks like a project upload token (a UUID), not an API key. {_KEY_HELP}"
    if re.search(r"\s", key):
        return "The key contains a space or line break. Copy just the key itself."
    if key.startswith("$2a$") and len(key) != 60:
        return (f"That key is {len(key)} characters, but they're normally 60, so part of it is missing. If you typed "
                f"it after a command, your terminal treats $ specially: put the key in single quotes, or run "
                f"`wowam config --api-key-prompt` and paste it there.")
    if not key.startswith("$2a$"):
        return f"That doesn't look like the usual CurseForge API key. {_KEY_HELP}"
    return None


def _registry_wow_roots() -> list[str]:
    """World of Warcraft folders the Windows registry knows about (InstallPath points at a _flavor_ folder)."""
    roots = []
    try:
        import winreg
    except ImportError:
        return roots
    for key in (r"SOFTWARE\WOW6432Node\Blizzard Entertainment\World of Warcraft",
                r"SOFTWARE\Blizzard Entertainment\World of Warcraft"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                p = Path(str(winreg.QueryValueEx(k, "InstallPath")[0]))
        except OSError:
            continue
        root = str(p.parent if re.fullmatch(r"_\w+_", p.name) else p)
        if root not in roots:
            roots.append(root)
    return roots


def detect_addons_dirs() -> list[Path]:
    """Look in the usual places for WoW AddOns folders (Windows, Wine/Proton prefixes, macOS)."""
    home = Path.home()
    roots = []
    if os.name == "nt":
        roots += [glob.escape(r) for r in _registry_wow_roots()]  # wherever Battle.net put it
        for drive in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            if not os.path.isdir(f"{drive}:/"):
                continue
            roots += [f"{drive}:/Program Files (x86)/World of Warcraft",
                      f"{drive}:/Program Files/World of Warcraft",
                      f"{drive}:/World of Warcraft",
                      f"{drive}:/Games/World of Warcraft"]
    elif sys.platform == "darwin":
        roots += ["/Applications/World of Warcraft"]
    else:
        prefixes = [
            home / "Games" / "*",                                   # Lutris default
            home / ".wine",
            home / ".local/share/bottles/bottles/*",                # Bottles
            home / ".var/app/com.usebottles.bottles/data/bottles/bottles/*",
            home / "Faugus" / "*",                                  # Faugus Launcher
            home / ".steam/steam/steamapps/compatdata/*/pfx",       # Steam/Proton
            home / ".local/share/Steam/steamapps/compatdata/*/pfx",
            home / ".var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps/compatdata/*/pfx",
            home / ".var/app/net.lutris.Lutris/data/lutris/prefixes/*",
        ]
        for p in prefixes:
            for sub in ("drive_c/Program Files (x86)/World of Warcraft",
                        "drive_c/Program Files/World of Warcraft"):
                roots.append(str(p / sub))
    found = []
    for r in roots:
        for root in glob.glob(r):
            for d in glob.glob(os.path.join(root, "_*_", "Interface", "AddOns")):
                p = Path(d)
                if p.is_dir() and p not in found:
                    found.append(p)
    return found


# --------------------------------------------------------------------------- TOC parsing

TOC_FIELD = re.compile(r"^##\s*([^:]+):\s*(.*)$")


def read_toc(folder: Path) -> dict:
    """Return the ## fields of an addon folder's .toc (first one found)."""
    tocs = sorted(folder.glob("*.toc"), key=lambda p: (p.stem != folder.name, len(p.name)))
    for toc in tocs:
        fields = {}
        try:
            text = toc.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            m = TOC_FIELD.match(line.strip())
            if m:
                fields.setdefault(m.group(1).strip(), m.group(2).strip())
        return fields
    return {}


# --------------------------------------------------------------------------- API client

class CurseForge:
    MAX_DOWNLOAD = 1 << 30  # 1 GiB: the largest addons are a few hundred MB

    def __init__(self, api_key: str, timeout: int = 30):
        if not api_key:
            raise WowamError(
                "No CurseForge API key set. Get one at https://console.curseforge.com "
                "then run: wowam config --api-key YOUR_KEY  (or set WOWAM_API_KEY)")
        self.api_key = api_key
        self.timeout = timeout
        self._pages: dict = {}  # catalogue pages already fetched for local search, so repeat lookups are free

    def _request(self, path: str, params: dict | None = None, body=None, retries: int = 3):
        url = API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        data = json.dumps(body).encode() if body is not None else None
        headers = {"x-api-key": self.api_key, "Accept": "application/json", "User-Agent": USER_AGENT}
        if data is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(retries):
            req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    raw = r.read()
                reply = json.loads(raw) if raw else {}
                if not isinstance(reply, dict):
                    raise ValueError("not an object")
                return reply
            except ValueError:  # not JSON: a sign-in page or proxy answered instead of CurseForge
                raise WowamError("CurseForge sent a reply that isn't its API's (is a sign-in page or proxy in the way?).")
            except urllib.error.HTTPError as e:
                if e.code == 403:
                    hint = key_problem(self.api_key) or "A brand-new key can take a while to be approved."
                    raise WowamError(f"CurseForge rejected the API key (403). {hint} "
                                     f"Check it with `wowam config --api-key-prompt`.")
                if e.code == 404:
                    raise WowamError(f"Not found: {path}")
                if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(2 ** attempt * 2)
                    continue
                raise WowamError(f"CurseForge API error {e.code} on {path}")
            except _NET_ERRORS as e:  # no connection, a dropped one, a timeout
                if attempt < retries - 1:
                    time.sleep(2 ** attempt)
                    continue
                raise WowamError(f"Network error talking to CurseForge: {getattr(e, 'reason', None) or e}")
        raise WowamError("Unreachable")

    # -- endpoints
    def version_types(self):
        return self._request(f"/v1/games/{WOW_GAME_ID}/version-types")["data"]

    def search(self, term: str = "", flavor: int | None = None, slug: str | None = None, page_size: int = 20):
        try:
            return self._request("/v1/mods/search", {
                "gameId": WOW_GAME_ID, "searchFilter": term or None, "slug": slug,
                "gameVersionTypeId": flavor, "sortField": 2, "sortOrder": "desc", "pageSize": page_size,
            })["data"]
        except WowamError as e:
            if "(403)" in str(e):
                raise SearchForbidden("CurseForge refused the search for this API key. Some keys can't search "
                                      "(an invalid key looks the same). Use `wowam browse` (or Browse in the "
                                      "GUI) to see popular addons, or install by numeric project ID.")
            raise

    def search_any(self, term: str = "", flavor: int | None = None, slug: str | None = None, page_size: int = 20,
                   scan_pages: int = 10, scan_page_size: int = 50, scan_flavor="same") -> dict:
        """search() when the key may search; otherwise scan the catalogue (most popular first, which browse
        allows) and filter it locally: every word of `term` must appear in an addon's name or slug, or `slug`
        must equal its slug exactly. Returns {'mods', 'local', 'scanned', 'truncated', 'limited'}.
        truncated=True: the scan stopped before the end, so less popular addons may be missing."""
        try:
            return {"mods": self.search(term, flavor, slug, page_size), "local": False, "scanned": 0,
                    "truncated": False, "limited": False}
        except SearchForbidden:
            pass
        words = (term or "").lower().split()
        sflavor = flavor if scan_flavor == "same" else scan_flavor  # the catalogue to scan (the game version)
        hits, scanned, index, reached_end, limited = [], 0, 0, False, False
        for _ in range(scan_pages):
            key = (sflavor, index, scan_page_size)
            if key not in self._pages:
                self._pages[key] = self.browse("popular", sflavor, scan_page_size, index)
            page = self._pages[key]
            limited = limited or page["limited"]
            for m in page["mods"]:
                scanned += 1
                if slug:
                    ok = m.get("slug") == slug
                else:
                    hay = f"{m.get('name', '')} {m.get('slug', '')}".lower()
                    ok = all(w in hay for w in words)
                if ok:
                    hits.append(m)
            index += len(page["mods"])
            if not page["mods"] or not page["more"]:
                reached_end = True
                break
            if (slug and hits) or len(hits) >= page_size:
                break
        done = reached_end or bool(slug and hits) or len(hits) >= page_size
        return {"mods": hits[:page_size], "local": True, "scanned": scanned, "truncated": not done,
                "limited": limited}

    def browse(self, sort: str = "popular", flavor: int | None = None, page_size: int = 25, index: int = 0) -> dict:
        """One page of addons, most popular / recently updated / most downloaded first, for one game flavor.
        Returns {'mods': [...], 'more': bool, 'limited': bool}. limited=True means this key can't search, so
        only CurseForge's short featured lists are available (and they don't page past their end)."""
        if sort not in BROWSE_SORTS:
            raise WowamError(f"Unknown sort '{sort}' (use: {', '.join(BROWSE_SORTS)}).")
        try:
            r = self._request("/v1/mods/search", {
                "gameId": WOW_GAME_ID, "gameVersionTypeId": flavor, "sortField": BROWSE_SORTS[sort],
                "sortOrder": "desc", "pageSize": page_size, "index": index})
        except WowamError as e:
            if "(403)" not in str(e):
                raise
            return self._browse_featured(sort, flavor, page_size, index)
        mods = r["data"]
        total = (r.get("pagination") or {}).get("totalCount")
        more = index + len(mods) < total if total is not None else len(mods) == page_size
        return {"mods": mods, "more": bool(more and index + page_size < 10000), "limited": False}

    def _browse_featured(self, sort: str, flavor: int | None, page_size: int, index: int) -> dict:
        feat = self._request("/v1/mods/featured", body={
            "gameId": WOW_GAME_ID, "excludedModIds": [], "gameVersionTypeId": flavor})["data"]
        pool: dict = {}
        for section in (("recentlyUpdated",) if sort == "updated" else ("popular", "featured")):
            for m in feat.get(section) or []:
                pool.setdefault(m["id"], m)
        mods = list(pool.values())
        if sort == "downloads":
            mods.sort(key=lambda m: m.get("downloadCount", 0), reverse=True)
        return {"mods": mods[index:index + page_size], "more": index + page_size < len(mods), "limited": True}

    def mod(self, mod_id: int):
        return self._request(f"/v1/mods/{mod_id}")["data"]

    def mods(self, mod_ids: list[int]):
        out = []
        for i in range(0, len(mod_ids), 100):
            out += self._request("/v1/mods", body={"modIds": mod_ids[i:i + 100], "filterPcOnly": True})["data"]
        return out

    def mod_files(self, mod_id: int, flavor: int | None, page_size: int = 50):
        return self._request(f"/v1/mods/{mod_id}/files",
                             {"gameVersionTypeId": flavor, "pageSize": page_size})["data"]

    def files(self, file_ids: list[int]):
        out = []
        for i in range(0, len(file_ids), 100):
            out += self._request("/v1/mods/files", body={"fileIds": file_ids[i:i + 100]})["data"]
        return out

    def download_url(self, mod_id: int, file_id: int):
        try:
            return self._request(f"/v1/mods/{mod_id}/files/{file_id}/download-url").get("data")
        except WowamError:
            return None

    def download(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    data = r.read(self.MAX_DOWNLOAD + 1)
                if len(data) > self.MAX_DOWNLOAD:
                    raise WowamError("Download is far larger than any addon; refusing it.")
                return data
            except _NET_ERRORS as e:
                if attempt == 2:
                    raise WowamError(f"Download failed: {e}")
                time.sleep(2 ** attempt)
        raise WowamError("Unreachable")

    def description(self, mod_id: int) -> str:
        """The addon's long description (HTML), the text its CurseForge page shows."""
        return self._request(f"/v1/mods/{mod_id}/description").get("data") or ""

    def changelog(self, mod_id: int, file_id: int) -> str:
        """One file's changelog (HTML)."""
        return self._request(f"/v1/mods/{mod_id}/files/{file_id}/changelog").get("data") or ""


# --------------------------------------------------------------------------- addon details
_BLOCKS = {"p", "div", "section", "article", "header", "footer", "table", "tr", "blockquote", "pre",
           "ul", "ol", "dl", "dt", "dd", "figure", "figcaption", "details", "summary", "center"}
_HEADINGS = {"h1": "h1", "h2": "h2", "h3": "h3", "h4": "h3", "h5": "h3", "h6": "h3"}
_INLINE = {"b": "b", "strong": "b", "i": "i", "em": "i", "u": "u", "code": "code", "kbd": "code", "tt": "code",
           "s": "s", "strike": "s", "del": "s"}


def _img_length(value) -> int | str | None:
    """An <img> width or height as the page gave it: pixels (int), a share of the page ("50%"), or None."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(px|%|r?em)?\s*(?:!important)?\s*", str(value or ""), re.I)
    if not m or float(m[1]) <= 0:
        return None
    n, unit = float(m[1]), (m[2] or "px").lower()
    if unit == "%":
        return f"{min(n, 100):g}%"
    return max(1, round(n * (16 if unit.endswith("em") else 1)))


def _img_size(attrs: dict) -> tuple:
    """(width, height) an author asked for, from the width/height attributes or the style (which wins, as in a
    browser; max-width counts when no width is set). Each is pixels, "N%" or None."""
    w, h = _img_length(attrs.get("width")), _img_length(attrs.get("height"))
    css = {}
    for part in str(attrs.get("style") or "").split(";"):
        k, _, v = part.partition(":")
        css[k.strip().lower()] = v
    w = _img_length(css.get("width")) or w or _img_length(css.get("max-width"))
    h = _img_length(css.get("height")) or h
    return w, h


class _DescriptionParser(HTMLParser):
    def __init__(self, base: str = ""):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.out: list = []      # ("text", str, tags, href) | ("img", src, alt, href, (width, height))
        self.styles: list = []   # open inline/heading/pre/quote tags
        self.links: list = []    # hrefs of open <a> tags
        self.lists: list = []    # [kind, counter] per open <ul>/<ol>
        self.skip = 0            # inside <script>/<style>
        self.at_line_start = True
        self.pending_space = False

    def _tail_newlines(self) -> int:
        n = 0
        for item in reversed(self.out):
            if item[0] != "text":
                return n
            t = item[1]
            stripped = t.rstrip("\n")
            n += len(t) - len(stripped)
            if stripped:
                return n
        return 99  # nothing yet: no blank lines at the very top

    def _break(self, lines: int = 1) -> None:
        have = self._tail_newlines()
        if have < lines:
            self._emit("\n" * (lines - have), raw=True)
        self.at_line_start, self.pending_space = True, False

    def _href(self):
        return self.links[-1] if self.links else None

    def _emit(self, text: str, raw: bool = False, plain: bool = False) -> None:
        tags = tuple(t for t in dict.fromkeys(self.styles) if not plain or t not in ("b", "i", "u", "s", "code"))
        href = None if plain else self._href()  # plain: a space between words, never underlined as a link
        if not raw:
            self.at_line_start = text.endswith("\n")
        last = self.out[-1] if self.out else None
        if last and last[0] == "text" and last[2] == tags and last[3] == href:
            self.out[-1] = ("text", last[1] + text, tags, href)
        else:
            self.out.append(("text", text, tags, href))

    def _url(self, url: str | None) -> str | None:
        url = (url or "").strip()
        if url.startswith("//"):
            url = "https:" + url
        url = urllib.parse.urljoin(self.base, url) if self.base else url
        return url if url.lower().startswith(("https://", "http://")) else None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "head", "title", "iframe", "noscript"):
            self.skip += 1
        elif tag == "br":
            self._emit("\n", raw=True)
            self.at_line_start, self.pending_space = True, False
        elif tag == "hr":
            self._break(1)
            self._emit("\u2500" * 24 + "\n", raw=True)
        elif tag in _HEADINGS:
            self._break(2)
            self.styles.append(_HEADINGS[tag])
        elif tag in ("ul", "ol"):
            self._break(1 if self.lists else 2)
            self.lists.append([tag, 0])
        elif tag == "li":
            self._break(1)
            depth = max(1, len(self.lists))
            kind = self.lists[-1] if self.lists else ["ul", 0]
            kind[1] += 1
            mark = f"{kind[1]}." if kind[0] == "ol" else "\u2022"
            self.styles.append("li")
            self._emit("    " * (depth - 1) + mark + " ", raw=True)
            self.at_line_start = True
        elif tag in _INLINE:
            self.styles.append(_INLINE[tag])
        elif tag == "a":
            self.links.append(self._url(a.get("href")))
        elif tag == "img":
            src = self._url(a.get("src") or a.get("data-src"))
            if src:
                self.out.append(("img", src, (a.get("alt") or "").strip(), self._href(), _img_size(a)))
                self.at_line_start = self.pending_space = False
        elif tag in _BLOCKS:
            self._break(2 if tag in ("p", "pre", "blockquote", "table") else 1)
            if tag == "pre":
                self.styles.append("pre")
            elif tag == "blockquote":
                self.styles.append("quote")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head", "title", "iframe", "noscript"):
            self.skip = max(0, self.skip - 1)
            return
        style = {**_HEADINGS, **_INLINE, "li": "li", "pre": "pre", "blockquote": "quote"}.get(tag)
        if style and style in self.styles:
            del self.styles[len(self.styles) - 1 - self.styles[::-1].index(style)]
        if tag == "a" and self.links:
            self.links.pop()
        elif tag in _HEADINGS:
            self._break(1)
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
            self._break(1 if self.lists else 2)
        elif tag in _BLOCKS:
            self._break(2 if tag in ("p", "pre", "blockquote", "table") else 1)

    def handle_data(self, data):
        if self.skip:
            return
        if "pre" in self.styles:
            self._emit(data)
            return
        words = data.split()
        if not words:
            self.pending_space = self.pending_space or bool(data) and not self.at_line_start
            return
        if (data[:1].isspace() or self.pending_space) and not self.at_line_start:
            self._emit(" ", plain=True)
        self.pending_space = data[-1:].isspace()
        self._emit(" ".join(words))


def description_runs(html: str, base: str = "") -> list:
    """Turn a CurseForge description or changelog (HTML) into runs a text view can show:
    ("text", text, tags, href) with tags from h1 h2 h3 b i u s code pre quote li, and
    ("img", url, alt, href, (width, height)) with the size the page asked for (pixels, "N%" or None each).
    Scripts, styles and embedded frames are dropped; only http(s) links and images are kept."""
    p = _DescriptionParser(base)
    try:
        p.feed(html or "")
        p.close()
    except Exception:  # malformed markup: show what was understood so far
        pass
    out = p.out
    while out and out[-1][0] == "text" and not out[-1][1].strip():
        out.pop()
    if out and out[-1][0] == "text":
        out[-1] = ("text", out[-1][1].rstrip(), out[-1][2], out[-1][3])
    return out


def description_text(html: str) -> str:
    """Plain-text version of a description (images become [image: alt])."""
    return "".join(r[1] if r[0] == "text" else f"[image{': ' + r[2] if r[2] else ''}]"
                   for r in description_runs(html))


def downloads_dir(cfg: dict | None = None) -> Path | None:
    """The folder the user's browser saves downloads to: config `downloads_dir` / WOWAM_DOWNLOADS_DIR, else the
    OS's Downloads folder (Windows known folder, XDG user-dirs on Linux), else ~/Downloads."""
    for v in (os.environ.get("WOWAM_DOWNLOADS_DIR"), (cfg or {}).get("downloads_dir")):
        if v and Path(v).expanduser().is_dir():
            return Path(v).expanduser()
    found = None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD),
                            ("d", ctypes.c_ubyte * 8)]
            fid = GUID(0x374DE290, 0x123F, 0x4565, (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B))
            buf = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(fid), 0, None, ctypes.byref(buf)) == 0:
                found = Path(buf.value)
                ctypes.windll.ole32.CoTaskMemFree(buf)
        except Exception:
            found = None
    else:
        try:
            dirs = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "user-dirs.dirs"
            m = re.search(r'^XDG_DOWNLOAD_DIR="([^"]+)"', dirs.read_text(encoding="utf-8"), re.M)
            if m:
                found = Path(m[1].replace("$HOME", str(Path.home())))
        except OSError:
            pass
    for d in (found, Path.home() / "Downloads"):
        if d and d.is_dir():
            return d
    return None


def clean_downloads_dir(value: str) -> str:
    """A `downloads_dir` setting as it should be stored: "" (follow the system) for nothing or "auto", else the
    folder's absolute path, so a relative one doesn't depend on where wowam is started from next time."""
    value = (value or "").strip()
    if value.lower() in ("", "auto"):
        return ""
    path = Path(os.path.abspath(os.path.expanduser(value)))
    if not path.is_dir():
        raise WowamError(f"Not a folder: {value}")
    return str(path)


def _zip_key(name: str) -> str:
    """Compare zip names the way browsers rename repeat downloads ("x(1).zip", "x (1).zip")."""
    return re.sub(r"\s*\(\d+\)(?=\.zip$)", "", (name or "").lower())


class DownloadWatch:
    """Waits for zips the user downloads by hand (addons whose authors block third-party downloads) to land in
    the Downloads folder. expect() starts waiting for an addon; poll() returns finished zips that appeared since,
    as (path, key) with key = the addon whose expected file name matches, else None (some zip: ask the user).
    A zip counts once its size held still between two polls and the browser's partial file is gone."""

    def __init__(self, folder, ttl: float = 1800):
        self.folder = Path(folder)
        self.ttl = ttl
        self.waiting: dict = {}   # key -> {"name", "files": set of _zip_key names, "until"}
        self.before: dict = {}    # zip name -> (size, mtime) when watching began: not new
        self.sizes: dict = {}     # zip name -> size seen at the last poll
        self.handed: set = set()  # (name, size, mtime) already returned

    def _zips(self) -> dict:
        out = {}
        try:
            with os.scandir(self.folder) as it:
                for e in it:
                    if e.name.lower().endswith(".zip") and e.is_file():
                        st = e.stat()
                        out[e.name] = (st.st_size, st.st_mtime_ns)
        except OSError:
            pass
        return out

    @property
    def active(self) -> bool:
        return bool(self.waiting)

    def expect(self, key: str, name: str, file_names=(), now: float | None = None) -> None:
        now = time.time() if now is None else now
        if not self.waiting:
            self.before, self.sizes = self._zips(), {}
        files = {_zip_key(f) for f in file_names if f}
        prev = self.waiting.get(key)
        self.waiting[key] = {"name": name, "files": files | (prev["files"] if prev else set()), "until": now + self.ttl}

    def cancel(self, key: str) -> None:
        self.waiting.pop(key, None)

    def move(self, folder) -> None:
        """Watch another folder from now on (the setting changed); zips already in it don't count as new."""
        if Path(folder) != self.folder:
            self.folder = Path(folder)
            self.before, self.sizes = self._zips(), {}

    def poll(self, now: float | None = None) -> list:
        now = time.time() if now is None else now
        for k in [k for k, w in self.waiting.items() if w["until"] < now]:
            del self.waiting[k]
        if not self.waiting:
            return []
        zips, ready = self._zips(), []
        try:  # Firefox writes "x.zip.part" next to an empty "x.zip"; Chromium writes "x.zip.crdownload"
            partial = {n.rsplit(".", 1)[0] for n in os.listdir(self.folder)
                       if n.lower().endswith((".part", ".crdownload"))}
        except OSError:
            partial = set()
        for name, (size, mtime) in zips.items():
            if self.before.get(name) == (size, mtime) or (name, size, mtime) in self.handed:
                continue
            if size == 0 or name in partial:
                self.sizes[name] = size
                continue
            if self.sizes.get(name) != size:  # still growing (or first seen): look again next time
                self.sizes[name] = size
                continue
            self.handed.add((name, size, mtime))
            key = next((k for k, w in self.waiting.items() if _zip_key(name) in w["files"]), None)
            if key:
                del self.waiting[key]
            ready.append((self.folder / name, key))
        return ready


# --------------------------------------------------------------------------- manager

def _locked(fn):
    """Run a Manager method while holding the AddOns folder's lock (see Manager._lock)."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock():
            return fn(self, *args, **kwargs)
    return wrapper


class Manager:
    LOCK_WAIT, LOCK_STALE = 60.0, 600.0  # seconds to wait for another wowam; age at which its lock is abandoned

    def __init__(self, cfg: dict, log=print):
        self.cfg = cfg
        self.log = log
        if not cfg.get("addons_dir"):
            raise WowamError("AddOns folder not set. Run `wowam detect`, then `wowam config --addons-dir PATH`.")
        self.addons = Path(cfg["addons_dir"]).expanduser()
        if not self.addons.is_dir():
            raise WowamError(f"AddOns folder does not exist: {self.addons}")
        self.interface = self.addons.parent
        self.state_path = self.interface / "wowam-state.json"
        self.backup_root = self.interface / "wowam-backup"
        self.disabled_root = self.interface / "wowam-disabled"  # switched-off addons wait here, out of WoW's sight
        self.cf = CurseForge(cfg.get("api_key", ""))
        self.flavor = self.resolve_flavor(cfg.get("flavor", "auto"))
        self.channel = CHANNELS.get(str(cfg.get("channel", "release")).lower(), 1)
        self.state = self._load_state()
        self._sig = self._state_sig()
        self._lock_depth = 0
        self._clean_stale()

    # -- state
    def _load_state(self) -> dict:
        if self.state_path.exists():
            try:
                state = json.loads(self.state_path.read_text(encoding="utf-8-sig"))
                if isinstance(state, dict) and isinstance(state.get("addons"), dict) and \
                        all(isinstance(e, dict) for e in state["addons"].values()):
                    return state
            except ValueError:  # bad JSON or bad UTF-8
                pass
            except OSError as e:
                raise WowamError(f"Can't read {self.state_path}: {e}")
            # os.replace: on Windows a plain rename fails when an earlier .corrupt.json is still there
            os.replace(self.state_path, self.state_path.with_suffix(".corrupt.json"))
            self.log("! State file was corrupt; moved aside and starting fresh (run `wowam scan`).")
        return {"version": 1, "addons": {}}

    def save_state(self):
        _atomic_write_json(self.state_path, self.state)
        self._sig = self._state_sig()

    def _state_sig(self):
        try:
            st = self.state_path.stat()
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def reload_state(self) -> bool:
        """Pick up what another wowam (the scheduled updater while the GUI is open, or the other way round)
        wrote since we last read or saved the state file. True if it had changed."""
        if self._state_sig() == self._sig:
            return False
        self.state = self._load_state()
        self._sig = self._state_sig()
        return True

    @contextlib.contextmanager
    def _lock(self, wait: float | None = None):
        """One wowam at a time changes an AddOns folder: Interface/wowam.lock exists while one is at work.
        Taking it also reloads the state file, so nobody saves over the other's changes. Re-entrant."""
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        path = self.interface / "wowam.lock"
        deadline = time.time() + (self.LOCK_WAIT if wait is None else wait)
        while True:
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                break
            except (FileExistsError, PermissionError):
                try:  # left behind by a wowam that was killed
                    if time.time() - path.stat().st_mtime > self.LOCK_STALE:
                        path.unlink()
                        continue
                except OSError:
                    pass
                if time.time() >= deadline:
                    raise WowamError("Another wowam (the scheduled updater, or a second window) is working on this "
                                     "AddOns folder; try again in a moment.")
                time.sleep(0.25)
            except OSError as e:
                raise WowamError(f"Can't write to {self.interface}: {e}")
        self._lock_depth = 1
        try:
            self.reload_state()
            yield
        finally:
            self._lock_depth = 0
            try:
                path.unlink()
            except OSError:
                pass

    def _clean_stale(self) -> None:
        """Remove staging folders a killed wowam left in Interface (older than an hour: not someone's install)."""
        for d in self.interface.glob(".wowam-*"):
            try:
                if d.is_dir() and time.time() - d.stat().st_mtime > 3600:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass

    @property
    def installed(self) -> dict:
        return self.state["addons"]

    # -- helpers
    def resolve_flavor(self, value) -> int:
        s = str(value).strip().lower()
        if s in ("", "auto"):
            s = flavor_from_path(self.addons)
            if not s:
                odd = next((p for p in self.addons.parts if re.fullmatch(r"_\w+_", p)), None)
                if odd:  # e.g. _classic_: which Classic it holds changes over time, so don't guess silently
                    self.log(f"! Can't tell the game version from the folder {odd}, so it's treated as retail. If "
                             f"that's wrong, set it in Settings or with `wowam config --flavor <name or ID>` "
                             f"(`wowam flavors` lists them).")
                s = "retail"
        # the name GitHub release.json files use for this flavor (None when only a numeric ID is known)
        self.packager_flavor = None if s.isdigit() else PACKAGER_FLAVORS.get(s, s.split()[0] if " " not in s else None)
        if s.isdigit():
            return int(s)
        if s in FLAVOR_ALIASES:
            return FLAVOR_ALIASES[s]
        cache = self.cfg.setdefault("flavor_cache", {})
        if s in cache:
            return cache[s]
        words = s.replace("_", " ").split()
        hits = [vt for vt in self.cf.version_types()
                if all(w in (vt.get("name", "") + " " + vt.get("slug", "")).lower().replace("_", " ") for w in words)]
        if not hits:
            raise WowamError(f"Unknown flavor '{value}'. Run `wowam flavors` to see valid IDs.")
        # "forever" should pick "WoW Forever", not "WoW Forever Beta"/PTR, unless asked for.
        noisy = lambda vt: any(t in vt.get("name", "").lower() and t not in s for t in ("beta", "ptr", "test"))
        best = sorted(hits, key=lambda vt: (noisy(vt), len(vt.get("name", ""))))[0]
        cache[s] = best["id"]
        try:  # remember it so later runs skip the lookup
            if CONFIG_PATH.exists():
                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
                raw.setdefault("flavor_cache", {})[s] = best["id"]
                save_config(raw)
        except (OSError, json.JSONDecodeError):
            pass
        self.log(f"Using CurseForge flavor '{best.get('name')}' (id {best['id']}).")
        return best["id"]

    def find_entry(self, ref: str):
        """Locate an installed addon by mod id, slug, name or folder name."""
        ref_l = ref.lower()
        for mid, e in self.installed.items():
            if ref_l in (mid.lower(), e.get("slug", "").lower(), e.get("name", "").lower()) or \
               ref_l in (f.lower() for f in e.get("folders", [])):
                return mid, e
        matches = [(m, e) for m, e in self.installed.items() if ref_l in e.get("name", "").lower()]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise WowamError(f"'{ref}' is ambiguous: " + ", ".join(e["name"] for _, e in matches))
        raise WowamError(f"No installed addon matches '{ref}'.")

    def resolve_mod(self, ref: str) -> dict:
        """Turn an id, slug or CurseForge URL into a mod object."""
        ref = ref.strip()
        m = re.search(r"curseforge\.com/wow/addons/([^/?#]+)", ref)
        if m:
            ref = m.group(1)
        if ref.isdigit():
            return self.cf.mod(int(ref))
        # Keys that can't search by name still work: search_any scans the popular catalogue locally.
        found = self.cf.search_any(slug=ref, page_size=5, scan_flavor=self.flavor)
        hits = [h for h in found["mods"] if h.get("slug") == ref]
        if hits:
            return hits[0]
        found = self.cf.search_any(term=ref, flavor=self.flavor, page_size=5)
        hits = found["mods"]
        if not hits:
            if found["local"]:
                raise WowamError(
                    f"Can't find '{ref}': this API key can't search CurseForge by name, and it isn't among the "
                    f"{found['scanned']} most popular addons I looked through. Use the numeric project ID instead "
                    f"(shown as 'Project ID' on the addon's page), or pick it from `wowam browse`.")
            raise WowamError(f"No CurseForge addon found for '{ref}'.")
        exact = [h for h in hits if h["name"].lower() == ref.lower()]
        if exact:
            return exact[0]
        raise WowamError(f"'{ref}' is not an exact slug. Did you mean: "
                         + ", ".join(f"{h['slug']} ({h['name']})" for h in hits))

    def _file_is_for_flavor(self, f: dict) -> bool:
        sgv = f.get("sortableGameVersions")
        return not sgv or any(v.get("gameVersionTypeId") == self.flavor for v in sgv)

    def latest_file_id(self, mod: dict, channel: int | None = None) -> int | None:
        channel = channel or self.channel
        cands = [i for i in mod.get("latestFilesIndexes", [])
                 if i.get("gameVersionTypeId") == self.flavor and i.get("releaseType", 1) <= channel]
        if cands:
            return max(i["fileId"] for i in cands)
        # Fallback: query the file list directly
        def for_flavor(f):  # don't trust the server-side filter alone
            sgv = f.get("sortableGameVersions")
            return not sgv or any(v.get("gameVersionTypeId") == self.flavor for v in sgv)
        files = [f for f in self.cf.mod_files(mod["id"], self.flavor)
                 if f.get("releaseType", 1) <= channel and f.get("isAvailable", True) and for_flavor(f)]
        return max((f["id"] for f in files), default=None)

    # -- install / update core
    def _extract(self, blob: bytes, mod_name: str) -> tuple[Path, list[str]]:
        try:
            zf = zipfile.ZipFile(io.BytesIO(blob))
        except zipfile.BadZipFile:
            raise WowamError(f"{mod_name}: downloaded file is not a valid zip")
        staging = Path(tempfile.mkdtemp(prefix=".wowam-", dir=self.interface))
        folders = set()
        try:
            for info in zf.infolist():
                name = info.filename.replace("\\", "/")
                parts = [p for p in name.split("/") if p not in ("", ".")]
                if not parts or parts[0] == "__MACOSX":
                    continue
                if name.startswith("/") or ".." in parts or re.match(r"^[A-Za-z]:", name):
                    raise WowamError(f"{mod_name}: zip contains an unsafe path ({info.filename}); refusing")
                if len(parts) == 1 and not info.is_dir():
                    continue  # stray file at zip root (README etc.)
                folders.add(parts[0])
                target = staging.joinpath(*parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as e:
            # a damaged or cut-off download, a password-protected zip, a compression method Python lacks
            shutil.rmtree(staging, ignore_errors=True)
            raise WowamError(f"{mod_name}: the zip can't be unpacked ({e}); download it again.")
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        if not folders:
            shutil.rmtree(staging, ignore_errors=True)
            raise WowamError(f"{mod_name}: zip contains no addon folders")
        return staging, self._unwrap(staging, sorted(folders))

    @staticmethod
    def _toc_names(folder: Path) -> set:
        """Addon names a folder's .toc files stand for ("Foo.toc", "Foo_Mainline.toc", "Foo-Classic.toc" -> Foo)."""
        flavor = r"[-_](mainline|classic|vanilla|tbc|bcc|wrath|wotlkc|cata|mists|forever)$"
        return {re.sub(flavor, "", p.stem, flags=re.I) for p in folder.glob("*.toc")}

    def _unwrap(self, staging: Path, folders: list[str]) -> list[str]:
        """Zips of a repository's source (GitHub's "Download ZIP") wrap everything in one folder such as
        Addon-main. WoW only loads a folder named like its .toc, so use the addon folders inside it, or give
        the folder its .toc's name."""
        if len(folders) != 1:
            return folders
        top = staging / folders[0]
        names = self._toc_names(top)
        if not names:
            inner = sorted(d.name for d in top.iterdir() if d.is_dir() and self._toc_names(d))
            if not inner:
                return folders
            wrap = staging / ".wrap"
            os.rename(top, wrap)
            for n in inner:
                os.rename(wrap / n, staging / n)
            shutil.rmtree(wrap, ignore_errors=True)
            return inner
        if len(names) == 1 and folders[0].lower() not in {n.lower() for n in names}:
            name = next(iter(names))
            os.rename(top, staging / name)
            return [name]
        return folders

    def _swap_in(self, mod_id: str, staging: Path, new_folders: list[str], old_folders: list[str]):
        backup = self.backup_root / re.sub(r"[^\w.-]", "_", mod_id)  # 'gh:owner/repo' isn't a legal dir name
        # the backup of the version before stays until this swap has worked
        prev = backup.with_name(backup.name + ".prev")
        shutil.rmtree(prev, ignore_errors=True)
        if backup.exists():
            try:
                os.rename(backup, prev)
            except OSError:
                shutil.rmtree(backup, ignore_errors=True)
        backup.mkdir(parents=True, exist_ok=True)
        moved, placed = [], []
        try:
            for f in sorted(set(old_folders) | set(new_folders)):
                live = self.addons / f
                if live.exists():
                    _move_dir(live, backup / f)
                    moved.append(f)
            for f in new_folders:
                _move_dir(staging / f, self.addons / f)
                placed.append(f)
        except Exception as e:
            for f in placed:  # our fresh copies
                shutil.rmtree(self.addons / f, ignore_errors=True)
            for f in moved:
                if (backup / f).exists() and not (self.addons / f).exists():
                    _move_dir(backup / f, self.addons / f)
            shutil.rmtree(backup, ignore_errors=True)
            if prev.exists():
                try:
                    os.rename(prev, backup)
                except OSError:
                    pass
            hint = " Close WoW (or whatever has the addon's files open) and try again." \
                if isinstance(e, PermissionError) else ""
            raise WowamError(f"Failed to install files ({e}); previous version restored.{hint}")
        else:
            shutil.rmtree(prev, ignore_errors=True)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def install_file(self, mod: dict, file: dict, pinned: bool = False, channel: str | None = None):
        url = file.get("downloadUrl") or self.cf.download_url(mod["id"], file["id"])
        if not url:
            raise ManualDownload(
                f"{mod['name']}: the author has disabled third-party downloads for this addon. "
                f"Download it yourself from {mod.get('links', {}).get('websiteUrl') or 'its CurseForge page'}, "
                f"then run: wowam install-file <downloaded.zip>  (wowam will keep checking it for updates).",
                mod=mod, file=file)
        self.log(f"  ↓ {mod['name']}  {file.get('displayName') or file.get('fileName')}")
        staging, new_folders = self._extract(self.cf.download(url), mod["name"])
        self._commit(mod, staging, new_folders, file=file, pinned=pinned, channel=channel)

    @_locked
    def _commit(self, mod: dict, staging: Path, new_folders: list[str], file: dict | None = None,
                pinned: bool = False, channel: str | None = None, version: str | None = None,
                extra: dict | None = None):
        """Swap extracted folders in (with backup/rollback) and record the addon in the state file."""
        mod_id = str(mod["id"])
        was_off = bool(self.installed.get(mod_id, {}).get("disabled"))
        old = [] if was_off else self.installed.get(mod_id, {}).get("folders", [])

        self._swap_in(mod_id, staging, new_folders, old)
        if was_off:  # a fresh install of a switched-off addon turns it back on
            shutil.rmtree(self._disabled_dir(mod_id), ignore_errors=True)

        # Folders another tracked addon owned now belong to this one. (After the swap: a failed swap puts
        # everything back, and must leave the other addon's entry as it was too.)
        for other_id, other in list(self.installed.items()):
            if other_id != mod_id:
                overlap = set(other.get("folders", [])) & set(new_folders)
                if overlap:
                    other["folders"] = [f for f in other["folders"] if f not in overlap]
                    self.log(f"  ! {', '.join(sorted(overlap))} moved from {other['name']} to {mod['name']}")
                    if not other["folders"]:  # nothing left: it's been replaced (e.g. GitHub -> hand-installed)
                        del self.installed[other_id]
                        self.log(f"  ! {other['name']} no longer owns any folders; stopped tracking it.")

        prev = self.installed.get(mod_id, {})
        file = file or {}
        self.installed[mod_id] = {
            "name": mod["name"], "slug": mod.get("slug", ""),
            "file_id": file.get("id"), "version": version or file.get("displayName") or file.get("fileName"),
            "file_date": file.get("fileDate", ""),
            "release_type": RELEASE_NAMES.get(file["releaseType"]) if file.get("releaseType") else None,
            "folders": new_folders, "pinned": pinned or prev.get("pinned", False),
            "channel": channel or prev.get("channel"), "installed_at": int(time.time()),
            "url": mod.get("links", {}).get("websiteUrl", ""),
        }
        self.installed[mod_id].update(extra or {})
        self.save_state()

    @_locked
    def install_local(self, path: str, mod_ref: str | None = None, delete_zip: bool = False) -> dict:
        """Install a zip the user downloaded by hand (for addons whose author blocks third-party downloads).
        The CurseForge project is read from X-Curse-Project-ID in the .toc unless mod_ref is given.
        With delete_zip, the zip is removed once it is installed; a zip that failed to install is always kept."""
        p = Path(path).expanduser()
        if not p.is_file():
            raise WowamError(f"No such file: {p}")
        staging, folders = self._extract(p.read_bytes(), p.name)
        try:
            tagged: dict[str, list[str]] = {}  # project id -> folders carrying it
            for f in folders:
                pid = read_toc(staging / f).get("X-Curse-Project-ID", "").strip()
                if pid.isdigit():
                    tagged.setdefault(pid, []).append(f)
            if not mod_ref and not tagged:  # some zips only carry the CurseForge page URL
                for f in folders:
                    site = read_toc(staging / f).get("X-Website", "")
                    if re.search(r"curseforge\.com/wow/addons/[^/?#\s]+", site):
                        mod_ref = site
                        break
            if mod_ref:
                mod = self.resolve_mod(mod_ref)
            elif tagged:
                mod = self.cf.mod(int(max(tagged, key=lambda k: len(tagged[k]))))
            else:
                mod = self._identify_zip(p.name, staging, folders)
                if not mod:
                    raise WowamError(f"{p.name}: no X-Curse-Project-ID in its .toc files and no CurseForge addon "
                                     f"has a file with this name; say which addon it is with --mod <slug|id|url>.")
                self.log(f"  · {p.name} carries no project ID; it matches {mod['name']} by file name.")
            try:  # identify the exact CurseForge file by its file name, so updates can be detected
                files = self.cf.mod_files(mod["id"], None)  # every flavor: catch a zip for the wrong game
            except WowamError:
                files = []
            # browsers rename repeat downloads "name(1).zip" / "name (1).zip"
            norm = lambda n: re.sub(r"\s*\(\d+\)(?=\.zip$)", "", (n or "").lower())
            match = next((f for f in files if norm(f.get("fileName")) == norm(p.name)), None)
            if match and not self._file_is_for_flavor(match):
                right = None
                try:
                    fid = self.latest_file_id(mod, self.channel)
                    right = self.cf.files([fid])[0] if fid else None
                except WowamError:
                    pass
                page = mod.get("links", {}).get("websiteUrl", "")
                hint = (f" Download {right['fileName']} from the Files tab instead"
                        f"{' (' + page + '/files/' + str(right['id']) + ')' if page else ''}."
                        if right else " Look for the build made for this game on the addon's Files tab.")
                raise WowamError(f"{p.name} is {mod['name']}'s {match.get('displayName') or 'other'} build, which "
                                 f"is for a different game version than this AddOns folder; not installed.{hint}")
            toc_ver = read_toc(staging / tagged.get(str(mod["id"]), folders)[0]).get("Version", "")
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        self.log(f"  ↓ {mod['name']}  {(match or {}).get('displayName') or p.name}  (from {p})")
        self._commit(mod, staging, folders, file=match,
                     version=None if match else f"{toc_ver or p.stem} (manual)",
                     extra={"manual": True, "toc_version": toc_ver})
        if delete_zip:  # only reached after a successful install; the addon is in AddOns now
            try:
                p.unlink()
                self.log(f"  · removed {p.name}")
            except OSError as e:  # e.g. still open in a browser; harmless
                self.log(f"  ! could not remove {p}: {e}")
        return self.installed[str(mod["id"])]

    def _identify_zip(self, zip_name: str, staging: Path, folders: list[str]) -> dict | None:
        """Zips from some authors have no project ID in the .toc. Search CurseForge for the addon's title and
        folder names, and accept a project only if it has a file named exactly like the zip."""
        norm = lambda n: re.sub(r"\s*\(\d+\)(?=\.zip$)", "", (n or "").lower())
        terms: list[str] = []
        for f in folders:
            t = re.sub(r"\|c[0-9a-fA-F]{8}|\|r", "", read_toc(staging / f).get("Title", "")).strip()
            terms += [t, re.sub(r"(?<=[a-z])(?=[A-Z])", " ", f)]
        seen: set = set()
        for term in dict.fromkeys(t for t in terms if t):
            try:
                mods = self.cf.search_any(term).get("mods", [])[:6]
            except WowamError:
                continue
            for mod in mods:
                if mod["id"] in seen:
                    continue
                seen.add(mod["id"])
                try:
                    files = self.cf.mod_files(mod["id"], None)
                except WowamError:
                    continue
                if any(norm(f.get("fileName")) == norm(zip_name) for f in files):
                    return mod
        return None

    def _pick_github_zip(self, rel: dict, zips: list) -> dict | None:
        """A release with several zips and no --asset: the one its release.json (written by the BigWigs
        packager most addons use) lists for this game flavor, else the only one that isn't a "nolib" build."""
        meta = next((a for a in rel.get("assets", []) if a.get("name") == "release.json"), None)
        if meta and self.packager_flavor:
            try:
                info = json.loads(self.cf.download(meta["browser_download_url"]))
                names = {r.get("filename") for r in info.get("releases", []) if not r.get("nolib") and any(
                    m.get("flavor") == self.packager_flavor for m in r.get("metadata") or [])}
            except (WowamError, ValueError, AttributeError, TypeError):
                names = set()
            hits = [a for a in zips if a["name"] in names]
            if len(hits) == 1:
                return hits[0]
        full = [a for a in zips if "nolib" not in a["name"].lower()]
        return full[0] if len(full) == 1 else None

    @_locked
    def install_github(self, spec: str, asset_pattern: str | None = None, pinned: bool = False) -> None:
        """Install/update from the latest GitHub release zip of 'owner/repo' (or a github.com URL)."""
        m = re.search(r"github\.com/([^/\s]+)/([^/\s?#]+)", spec) or re.fullmatch(r"([\w.-]+)/([\w.-]+)", spec.strip())
        if not m:
            raise WowamError(f"'{spec}' is not a GitHub repo (use owner/repo or a github.com URL).")
        name = re.sub(r"\.git$", "", m.group(2))
        repo = f"{m.group(1)}/{name}"
        rel = _github_latest(repo)
        zips = [a for a in rel.get("assets", []) if a.get("name", "").lower().endswith(".zip")]
        if asset_pattern:
            try:
                zips = [a for a in zips if re.search(asset_pattern, a["name"], re.I)]
            except re.error as e:
                raise WowamError(f"--asset '{asset_pattern}' is not a valid regular expression: {e}")
        if not zips:
            raise WowamError(f"{repo} {rel.get('tag_name')}: the release has no matching .zip asset "
                             f"(the author may not publish addon zips on GitHub).")
        if len(zips) > 1:
            pick = self._pick_github_zip(rel, zips)
            if not pick:
                raise WowamError(f"{repo} {rel.get('tag_name')} has several zips ({', '.join(a['name'] for a in zips)}); "
                                 f"pick one with --asset <regex>.")
            zips = [pick]
        asset, tag = zips[0], rel.get("tag_name") or rel.get("name") or "?"
        key = f"gh:{repo}"
        mod = {"id": key, "name": repo.split("/")[1], "slug": repo.split("/")[1].lower(),
               "links": {"websiteUrl": f"https://github.com/{repo}"}}
        self.log(f"  ↓ {mod['name']}  {tag}  (GitHub {repo})")
        staging, folders = self._extract(self.cf.download(asset["browser_download_url"]), mod["name"])
        self._commit(mod, staging, folders, pinned=pinned, version=tag,
                     extra={"source": "github", "repo": repo, "tag": tag, "asset_pattern": asset_pattern,
                            "file_date": rel.get("published_at", "")})

    @_locked
    def install(self, ref: str, channel: str | None = None, _seen=None) -> None:
        _seen = _seen if _seen is not None else set()
        mod = self.resolve_mod(ref)
        if mod["id"] in _seen:
            return
        _seen.add(mod["id"])
        ch = CHANNELS[channel] if channel else self.channel
        fid = self.latest_file_id(mod, ch)
        if not fid:
            raise WowamError(f"{mod['name']} has no {RELEASE_NAMES[ch]}-or-better file for this game flavor yet "
                             f"(try --channel beta, or check its CurseForge page for a separate Forever project).")
        file = self.cf.files([fid])[0]
        self.install_file(mod, file, channel=channel)
        if self.cfg.get("install_dependencies", True):
            for dep in file.get("dependencies", []):
                if dep.get("relationType") == REQUIRED_DEPENDENCY and str(dep["modId"]) not in self.installed:
                    self.log(f"  + dependency of {mod['name']}:")
                    try:
                        self.install(str(dep["modId"]), _seen=_seen)
                    except WowamError as e:
                        self.log(f"  ! could not install dependency {dep['modId']}: {e}")

    def check_updates(self) -> list[dict]:
        """Return [{id, entry, mod, latest_file_id, latest_version, blocked}] for addons with a newer file.

        `blocked` means the author disallows third-party downloads (or it was installed by hand), so
        wowam can report the update but the user has to download the zip and run `install-file`."""
        out, synced, cands = [], {}, []
        self.reload_state()
        ids = [int(i) for i in self.installed if i.isdigit()]
        for mod in (self.cf.mods(ids) if ids else []):
            mid = str(mod["id"])
            entry = self.installed.get(mid)
            if not entry or entry.get("pinned") or entry.get("disabled"):
                continue
            ch = CHANNELS.get(entry.get("channel") or "", self.channel)
            fid = self.latest_file_id(mod, ch)
            if not fid:
                continue
            blocked = bool(entry.get("manual") or mod.get("allowModDistribution") is False)
            cands.append((mid, entry, mod, fid, blocked))
        need = sorted({fid for _, entry, _, fid, blocked in cands if blocked or fid != entry.get("file_id")})
        files = {f["id"]: f for f in self.cf.files(need)} if need else {}  # one request for all of them
        for mid, entry, mod, fid, blocked in cands:
            latest = files.get(fid, {})
            if blocked and entry.get("file_id") is None:
                # Installed by hand and not matched to a CurseForge file: compare the .toc version instead.
                if _version_in(entry.get("toc_version", ""), f"{latest.get('displayName')} {latest.get('fileName')}"):
                    entry["file_id"] = synced[mid] = fid
                    continue
            # Only a newer file is an update: one installed by hand may be an alpha newer than the channel's latest.
            if entry.get("file_id") is None or fid > entry["file_id"]:
                out.append({"id": mid, "entry": entry, "mod": mod, "latest_file_id": fid, "blocked": blocked,
                            "latest_version": latest.get("displayName") or latest.get("fileName") or str(fid)})
        for key, entry in list(self.installed.items()):
            if entry.get("source") != "github" or entry.get("pinned") or entry.get("disabled"):
                continue
            try:
                tag = _github_latest(entry["repo"]).get("tag_name")
            except WowamError as e:  # a deleted repo or GitHub's rate limit mustn't hide every other update
                self.log(f"  ! {entry.get('name', key)}: couldn't check GitHub ({e})")
                continue
            if tag and tag != entry.get("tag"):
                out.append({"id": key, "entry": entry, "mod": None, "latest_file_id": None, "blocked": False,
                            "latest_version": tag})
        if synced:
            try:
                with self._lock(wait=2):  # may have reloaded: apply to what is in the file now
                    for mid, fid in synced.items():
                        if mid in self.installed and self.installed[mid].get("file_id") is None:
                            self.installed[mid]["file_id"] = fid
                    self.save_state()
            except WowamError:
                pass  # someone else is at work; it is worked out again at the next check
        return out

    def manual_url(self, p: dict) -> str:
        """The CurseForge page of the exact file to download for a pending update (or the addon page)."""
        url = p["entry"].get("url") or (p["mod"] or {}).get("links", {}).get("websiteUrl", "")
        fid = p.get("latest_file_id")
        return f"{url}/files/{fid}" if (url and fid) else url

    def manual_notice(self, p: dict) -> str:
        where = self.manual_url(p)
        return (f"{p['entry']['name']}: {p['entry'].get('version')}  →  {p['latest_version']} "
                f"(manual download: {where}, then `wowam install-file <zip>`)")

    @_locked
    def update(self, refs: list[str] | None = None) -> tuple[int, list[str]]:
        pending = self.check_updates()
        if refs:
            wanted = {self.find_entry(r)[0] for r in refs}
            pending = [p for p in pending if p["id"] in wanted]
        if not pending:
            self.log("Everything is up to date.")
            return 0, []
        manual = [p for p in pending if p["blocked"]]
        auto = [p for p in pending if not p["blocked"]]
        for p in manual:
            self.log(f"  ! needs manual download — {self.manual_notice(p)}")
        files = {}
        cf_ids = [p["latest_file_id"] for p in auto if p["latest_file_id"]]
        if cf_ids:
            files = {f["id"]: f for f in self.cf.files(cf_ids)}
        ok, failed = 0, []
        for p in auto:
            try:
                if p["entry"].get("source") == "github":
                    self.install_github(p["entry"]["repo"], p["entry"].get("asset_pattern"))
                else:
                    self.install_file(p["mod"], files[p["latest_file_id"]])
                ok += 1
            except ManualDownload as e:  # author blocked it after all: same as a manual addon
                self.log(f"  ! {e}")
            except (WowamError, KeyError) as e:
                failed.append(f"{p['entry']['name']}: {e}")
                self.log(f"  ! {p['entry']['name']}: {e}")
        self.log(f"Updated {ok} addon(s)" + (f", {len(failed)} failed." if failed else ".")
                 + (f" {len(manual)} need a manual download." if manual else ""))
        return ok, failed

    @_locked
    def remove(self, ref: str):
        mid, entry = self.find_entry(ref)
        # Move the folders out with atomic renames first, as an install does: deleting in place stops half-way
        # when WoW has a file open, leaving a broken addon that is no longer tracked.
        trash = Path(tempfile.mkdtemp(prefix=".wowam-rm-", dir=self.interface))
        home = self._disabled_dir(mid) if entry.get("disabled") else self.addons  # where its folders are now
        moved = []
        try:
            for f in entry.get("folders", []):
                if (home / f).is_dir():
                    _move_dir(home / f, trash / f)
                    moved.append(f)
        except OSError as e:
            for f in moved:
                _move_dir(trash / f, home / f)
            shutil.rmtree(trash, ignore_errors=True)
            raise WowamError(f"Couldn't remove {entry['name']} ({e}); nothing was changed. "
                             f"Close WoW (or whatever has the addon's files open) and try again.")
        shutil.rmtree(trash, ignore_errors=True)
        if entry.get("disabled"):
            shutil.rmtree(self._disabled_dir(mid), ignore_errors=True)
        del self.installed[mid]
        self.save_state()
        self.log(f"Removed {entry['name']} ({', '.join(entry.get('folders', []))})")

    def _disabled_dir(self, mod_id: str) -> Path:
        return self.disabled_root / re.sub(r"[^\w.-]", "_", mod_id)

    @_locked
    def set_enabled(self, ref: str, enabled: bool) -> bool:
        """Switch an addon off (its folders move to Interface/wowam-disabled, so WoW doesn't load them) or back on,
        without uninstalling. All-or-nothing, like remove. Returns False when it already was that way."""
        mid, entry = self.find_entry(ref)
        if bool(entry.get("disabled")) == (not enabled):
            return False
        away = self._disabled_dir(mid)
        src, dst = (away, self.addons) if enabled else (self.addons, away)
        folders = entry.get("folders", [])
        if enabled:
            clash = [f for f in folders if (dst / f).exists()]
            if clash:
                raise WowamError(f"Can't enable {entry['name']}: {', '.join(clash)} already exists in the AddOns "
                                 f"folder. Remove or rename it first.")
        moved = []
        try:
            dst.mkdir(parents=True, exist_ok=True)
            for f in folders:
                if (src / f).is_dir():
                    _move_dir(src / f, dst / f)
                    moved.append(f)
        except OSError as e:
            for f in moved:
                _move_dir(dst / f, src / f)
            raise WowamError(f"Couldn't {'enable' if enabled else 'disable'} {entry['name']} ({e}); nothing was "
                             f"changed. Close WoW (or whatever has the addon's files open) and try again.")
        if enabled:
            entry.pop("disabled", None)
            try:
                away.rmdir()
            except OSError:
                pass
        else:
            entry["disabled"] = True
        self.save_state()
        self.log(f"{'Enabled' if enabled else 'Disabled'} {entry['name']}")
        return True

    def set_pinned(self, ref: str, pinned: bool):
        with self._lock(wait=3):  # short: the GUI calls this from its own thread
            mid, entry = self.find_entry(ref)
            entry["pinned"] = pinned
            self.save_state()
        self.log(f"{'Pinned' if pinned else 'Unpinned'} {entry['name']}")

    @_locked
    def scan(self) -> tuple[int, list[str]]:
        """Adopt addons already in the AddOns folder using the X-Curse-Project-ID in their .toc."""
        tracked = {f for e in self.installed.values() for f in e.get("folders", [])}
        by_project: dict[str, list[str]] = {}
        unknown = []
        for d in sorted(p for p in self.addons.iterdir() if p.is_dir()):
            if d.name in tracked or d.name.startswith("Blizzard_"):
                continue
            pid = read_toc(d).get("X-Curse-Project-ID", "").strip()
            if pid.isdigit():
                by_project.setdefault(pid, []).append(d.name)
            else:
                unknown.append(d.name)
        if not by_project:
            self.log("No new CurseForge-tagged addons found.")
            return 0, unknown
        mods = {str(m["id"]): m for m in self.cf.mods([int(p) for p in by_project])}
        added = 0
        for pid, folders in by_project.items():
            mod = mods.get(pid)
            if not mod:
                unknown += folders
                continue
            toc_ver = read_toc(self.addons / folders[0]).get("Version", "?")
            entry = self.installed.setdefault(pid, {
                "name": mod["name"], "slug": mod.get("slug", ""), "file_id": None,
                "version": f"{toc_ver} (unverified)", "file_date": "", "release_type": None,
                "folders": [], "pinned": False, "channel": None, "installed_at": 0,
                "url": mod.get("links", {}).get("websiteUrl", ""), "toc_version": toc_ver,
            })
            entry["folders"] = sorted(set(entry["folders"]) | set(folders))
            added += 1
            self.log(f"  + {mod['name']}  [{', '.join(folders)}]")
        self.save_state()
        self.log(f"Adopted {added} addon(s). Their exact version is unknown, so the next "
                 f"update will reinstall the latest file once to sync them.")
        if unknown:
            self.log(f"Not on CurseForge / not tagged (left alone): {', '.join(unknown)}")
        return added, unknown


# --------------------------------------------------------------------------- scheduling

FROZEN = bool(getattr(sys, "frozen", False))  # running as a PyInstaller .exe: no separate Python or script


def _self_cmd() -> list[str]:
    return [sys.executable] if FROZEN else [sys.executable, str(Path(__file__).resolve())]


def create_shortcut(dest_dir: Path | None = None) -> Path:
    """Put a 'WoW Addon Manager' shortcut that opens the GUI on the desktop (or in dest_dir)."""
    exe, *rest = _self_cmd()
    if os.name == "nt":
        exe = exe.replace("python.exe", "pythonw.exe")  # no console window
        q = lambda s: str(s).replace("'", "''")
        if dest_dir is None:
            out = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  "[Environment]::GetFolderPath('Desktop')"], capture_output=True, text=True, **_HIDDEN)
            dest_dir = Path(out.stdout.strip() or Path.home() / "Desktop")
        link = Path(dest_dir) / "WoW Addon Manager.lnk"
        args = " ".join(f'"{r}"' for r in rest + ["gui"])
        ps = (f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{q(link)}');"
              f"$s.TargetPath='{q(exe)}';$s.Arguments='{q(args)}';"
              f"$s.WorkingDirectory='{q(Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent)}';"
              f"$s.Description='World of Warcraft addon manager';$s.Save()")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, **_HIDDEN)
        if r.returncode != 0 or not link.exists():
            raise WowamError(f"Couldn't create the shortcut: {r.stderr.strip() or 'unknown error'}")
        return link
    if sys.platform.startswith("linux"):
        if dest_dir is None:
            desk = Path.home() / "Desktop"
            dest_dir = desk if desk.is_dir() else Path.home() / ".local" / "share" / "applications"
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        link = Path(dest_dir) / "wowam.desktop"
        link.write_text("[Desktop Entry]\nType=Application\nName=WoW Addon Manager\n"
                        "Comment=World of Warcraft addon manager\nTerminal=false\n"
                        "Exec=" + " ".join(f'"{c}"' for c in [exe] + rest + ["gui"]) + "\n")
        link.chmod(0o755)
        return link
    raise WowamError("Creating shortcuts isn't supported on this OS.")


# --------------------------------------------------------------------------- self-update (from GitHub Releases)

UPDATE_REPO = os.environ.get("WOWAM_UPDATE_REPO", "Quarles99/wowam")
UPDATE_ASSET = "wowam.exe"          # the Release asset, plus UPDATE_ASSET + ".sha256" next to it
UPDATE_INTERVAL = 24 * 3600


def _version_tuple(v: str) -> tuple:
    nums = re.findall(r"\d+", str(v).lstrip("vV").split("-")[0])
    return tuple(int(n) for n in nums[:4]) or (0,)


def newer_release() -> dict | None:
    """The latest GitHub Release of wowam itself if it's newer than the running version, else None.
    Raises WowamError on network/API problems."""
    rel = _github_latest(UPDATE_REPO)
    tag = rel.get("tag_name") or ""
    if _version_tuple(tag) <= _version_tuple(__version__):
        return None
    assets = {a.get("name"): a.get("browser_download_url") for a in rel.get("assets", [])}
    return {"version": tag.lstrip("vV"), "tag": tag, "notes": rel.get("body") or "",
            "page": rel.get("html_url") or f"https://github.com/{UPDATE_REPO}/releases/tag/{tag}",
            "exe_url": assets.get(UPDATE_ASSET), "sha_url": assets.get(UPDATE_ASSET + ".sha256")}


def update_config_file(**values) -> None:
    """Change just these keys in config.json. (save_config(cfg) would also persist overrides such as an
    API key that came from the environment.)"""
    try:
        set_config_values(**values)
    except (WowamError, OSError):
        pass


def set_config_values(**values) -> None:
    """update_config_file that reports problems: what the `config` command and Settings-like changes use."""
    raw = {}
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError) as e:
            raise WowamError(f"Config file is corrupt ({CONFIG_PATH}): {e}")
        if not isinstance(raw, dict):
            raise WowamError(f"Config file is corrupt ({CONFIG_PATH}): it should hold one {{...}} object.")
    raw.update(values)
    save_config(raw)


def clean_addons_dir(value: str) -> str:
    """An AddOns folder as it should be stored: absolute, so the scheduled job and the GUI find it whatever
    folder they start in."""
    path = Path(os.path.abspath(os.path.expanduser((value or "").strip())))
    if not (value or "").strip() or not path.is_dir():
        raise WowamError(f"AddOns folder does not exist: {value}")
    return str(path)


def check_self_update(cfg: dict, force: bool = False) -> dict | None:
    """The quiet once-a-day check. Never raises: a failed check must never get in the way."""
    if not force:
        if not cfg.get("check_for_updates", True):
            return None
        if time.time() - float(cfg.get("last_update_check") or 0) < UPDATE_INTERVAL:
            return None
    try:
        info = newer_release()
    except WowamError:
        return None  # not counted as checked: the GUI asks again within the hour
    cfg["last_update_check"] = int(time.time())
    update_config_file(last_update_check=cfg["last_update_check"])
    if info and not force and info["version"] == cfg.get("skipped_version"):
        return None
    return info


def _http_get(url: str, limit: int) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read(limit + 1)
    except _NET_ERRORS as e:
        raise WowamError(f"Download failed: {e}")
    if len(data) > limit:
        raise WowamError("Download is larger than expected; refusing it.")
    return data


def apply_self_update(info: dict, log=print) -> Path:
    """Replace the running wowam.exe with the release's, after checking its SHA-256. Only for the packaged
    exe. A running exe can be renamed but not overwritten, so the old one becomes wowam.exe.old (removed on
    the next start) and the new one takes its name. Any failure leaves the current exe untouched."""
    if not FROZEN:
        raise WowamError(f"Self-update only replaces the packaged wowam.exe. You're running from source: "
                         f"download the new version from {info['page']}.")
    if not info.get("exe_url") or not info.get("sha_url"):
        raise WowamError(f"That release has no {UPDATE_ASSET} with a checksum. Get it from {info['page']}.")
    exe = Path(sys.executable)
    new, old = exe.with_name(exe.name + ".new"), exe.with_name(exe.name + ".old")
    try:
        log(f"Downloading wowam {info['version']}…")
        want = re.match(r"\s*([0-9a-fA-F]{64})", _http_get(info["sha_url"], 4096).decode("ascii", "replace"))
        if not want:
            raise WowamError("The release's checksum file couldn't be read; nothing was changed.")
        blob = _http_get(info["exe_url"], 200 << 20)
        if hashlib.sha256(blob).hexdigest() != want.group(1).lower():
            raise WowamError("The download didn't match its checksum; nothing was changed.")
        if os.name == "nt" and blob[:2] != b"MZ":
            raise WowamError("The download isn't a Windows program; nothing was changed.")
        new.write_bytes(blob)
        os.chmod(new, exe.stat().st_mode)
        try:
            old.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            raise WowamError(f"Couldn't clear the previous update's leftover file ({e}); try again after restarting.")
        try:
            os.replace(exe, old)
        except OSError as e:
            raise WowamError(f"Couldn't move the current wowam.exe aside ({e}); nothing was changed.")
        try:
            os.replace(new, exe)
        except OSError as e:
            os.replace(old, exe)  # put the working one back
            raise WowamError(f"Couldn't put the new wowam.exe in place ({e}); the current one was kept.")
    finally:
        try:
            new.unlink()
        except OSError:
            pass
    return exe


def cleanup_after_update() -> None:
    """Delete the previous exe left behind by a self-update (it's unlocked once that process has exited)."""
    if FROZEN:
        try:
            exe = Path(sys.executable)
            exe.with_name(exe.name + ".old").unlink()
        except OSError:
            pass


def relaunch(args=("gui",)) -> None:
    """Start a fresh copy of ourselves (after a self-update). The PyInstaller variable stops the child from
    reusing this process's unpacked files."""
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    subprocess.Popen(_self_cmd() + list(args), env=env, creationflags=flags, close_fds=True)


# The packaged exe has no console, so a console program it starts (schtasks, powershell) would flash a window.
_HIDDEN = {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW


def schedule(every_minutes: int) -> str:
    cmd = _self_cmd() + ["update", "--quiet"]
    if os.name == "nt":
        exe = cmd[0].replace("python.exe", "pythonw.exe")  # no console window popping up
        tr = " ".join(f'"{c}"' for c in [exe] + cmd[1:-2]) + " update --quiet"
        if not 1 <= every_minutes <= 1439:
            raise WowamError("Windows can repeat a task every 1 to 1439 minutes.")
        try:
            r = subprocess.run(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(every_minutes),
                                "/TN", "wowam-update", "/TR", tr], capture_output=True, text=True, **_HIDDEN)
        except OSError as e:
            raise WowamError(f"Couldn't run schtasks: {e}")
        if r.returncode != 0:
            raise WowamError(f"Windows refused to create the task: {(r.stderr or r.stdout).strip() or 'unknown error'}")
        return f"Windows Task Scheduler task 'wowam-update' runs every {every_minutes} min."
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        unit_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        exec_line = " ".join(f'"{c}"' for c in cmd)
        (unit_dir / "wowam-update.service").write_text(
            "[Unit]\nDescription=Update WoW addons from CurseForge\n"
            "Wants=network-online.target\nAfter=network-online.target\n\n"
            f"[Service]\nType=oneshot\nExecStart={exec_line}\n")
        (unit_dir / "wowam-update.timer").write_text(
            "[Unit]\nDescription=Periodic WoW addon updates\n\n"
            f"[Timer]\nOnBootSec=3min\nOnUnitActiveSec={every_minutes}min\nPersistent=true\n\n"
            "[Install]\nWantedBy=timers.target\n")
        for args in (["daemon-reload"], ["enable", "--now", "wowam-update.timer"]):
            r = subprocess.run(["systemctl", "--user"] + args, capture_output=True, text=True)
            if r.returncode != 0:
                raise WowamError(f"systemctl --user {' '.join(args)} failed: {r.stderr.strip() or 'unknown error'}")
        return (f"systemd user timer 'wowam-update.timer' runs every {every_minutes} min. "
                f"Logs: journalctl --user -u wowam-update")
    return ("Automatic scheduling isn't supported on this OS. Add this to cron/launchd instead:\n  "
            + " ".join(cmd))


def unschedule() -> str:
    if os.name == "nt":
        r = subprocess.run(["schtasks", "/Delete", "/F", "/TN", "wowam-update"], capture_output=True, text=True,
                           **_HIDDEN)
        return "Removed scheduled task." if r.returncode == 0 else "There was no scheduled task to remove."
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "disable", "--now", "wowam-update.timer"], check=False)
        unit_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"
        for n in ("wowam-update.service", "wowam-update.timer"):
            (unit_dir / n).unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        return "Removed systemd timer."
    return "Nothing to remove."


# --------------------------------------------------------------------------- CLI

def _fmt_table(rows: list[list[str]], headers: list[str]) -> str:
    widths = [max(len(str(x)) for x in col) for col in zip(headers, *rows)]
    line = lambda r: "  ".join(str(c).ljust(w) for c, w in zip(r, widths)).rstrip()
    return "\n".join([line(headers), line(["-" * w for w in widths])] + [line(r) for r in rows])


def _print_mods(hits: list, m=None, rank_from: int | None = None) -> None:
    """Table of search/browse results; flags addons whose author blocks third-party downloads."""
    rows = []
    for n, h in enumerate(hits):
        row = [h["id"], h["slug"], h["name"][:40], f"{h.get('downloadCount', 0):,.0f}",
               "manual" if h.get("allowModDistribution") is False else "auto",
               "yes" if m and str(h["id"]) in m.installed else ""]
        rows.append([rank_from + n] + row if rank_from is not None else row)
    headers = ["ID", "SLUG", "NAME", "DOWNLOADS", "DOWNLOAD", "INSTALLED"]
    print(_fmt_table(rows, (["#"] + headers) if rank_from is not None else headers) if rows else "No results.")
    manual = [h for h in hits if h.get("allowModDistribution") is False]
    if manual:
        print("\nThe author blocks third-party downloads for these ('manual'). Download the zip from the "
              "page, then run `wowam install-file <zip>`:")
        for h in manual:
            print(f"  {h['name']}: {h.get('links', {}).get('websiteUrl', '')}")


def main(argv=None) -> int:
    cleanup_after_update()
    for stream in (sys.stdout, sys.stderr):  # piped Windows output is cp1252; don't die on arrows/accents
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="wowam", description="WoW addon manager (CurseForge)")
    ap.add_argument("--addons-dir", help="override the AddOns folder for this run")
    ap.add_argument("--flavor", help="override game flavor for this run (retail, classic, or numeric ID)")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("config", help="show or change settings")
    c.add_argument("--api-key", help="your CurseForge key (keys contain $: use single quotes, or --api-key-prompt)")
    c.add_argument("--api-key-prompt", action="store_true",
                   help="paste the key at a hidden prompt (avoids shell quoting problems)")
    c.add_argument("--addons-dir", dest="set_dir")
    c.add_argument("--flavor", dest="set_flavor"); c.add_argument("--channel", choices=CHANNELS)
    c.add_argument("--deps", choices=["on", "off"], help="auto-install required dependencies")
    c.add_argument("--theme", choices=THEMES, help="GUI look: warcraft (classic WoW art), or plain auto (follows the OS), light, dark")
    c.add_argument("--downloads-dir", dest="set_downloads",
                   help="folder the GUI watches for addon zips you download by hand ('auto' = your Downloads folder)")

    sub.add_parser("detect", help="find WoW AddOns folders on this machine")
    sub.add_parser("flavors", help="list CurseForge WoW game-flavor IDs")
    s = sub.add_parser("search", help="search CurseForge"); s.add_argument("term", nargs="+")
    br = sub.add_parser("browse", help="browse the most popular addons for your game version")
    br.add_argument("--sort", choices=list(BROWSE_SORTS), default="popular",
                    help="popular (default), updated (recently updated) or downloads (all-time)")
    br.add_argument("--limit", type=int, default=25, help="addons per page (max 50)")
    br.add_argument("--page", type=int, default=1)
    i = sub.add_parser("install", help="install by slug, id or URL (or --github owner/repo)")
    i.add_argument("refs", nargs="+")
    i.add_argument("--channel", choices=CHANNELS, help="per-addon channel (e.g. beta)")
    i.add_argument("--github", action="store_true", help="refs are GitHub 'owner/repo' (latest release zip)")
    i.add_argument("--asset", help="regex to pick the release zip when a GitHub release has several")
    f = sub.add_parser("install-file", help="install a zip you downloaded by hand (author blocks third-party downloads)")
    f.add_argument("files", nargs="+"); f.add_argument("--mod", help="slug/id/URL if the zip has no X-Curse-Project-ID")
    f.add_argument("--delete-zip", action="store_true", help="delete each zip after it installed successfully")
    sub.add_parser("list", help="list installed addons")
    sub.add_parser("check", help="check for updates without installing")
    u = sub.add_parser("update", help="update all (or named) addons"); u.add_argument("refs", nargs="*")
    u.add_argument("--quiet", action="store_true")
    r = sub.add_parser("remove", help="uninstall an addon"); r.add_argument("refs", nargs="+")
    p = sub.add_parser("disable", help="switch an addon off without uninstalling it"); p.add_argument("refs", nargs="+")
    p = sub.add_parser("enable", help="switch a disabled addon back on"); p.add_argument("refs", nargs="+")
    p = sub.add_parser("pin", help="freeze an addon at its current version"); p.add_argument("refs", nargs="+")
    p = sub.add_parser("unpin", help="allow updates again"); p.add_argument("refs", nargs="+")
    sub.add_parser("scan", help="adopt addons already in your AddOns folder")
    w = sub.add_parser("watch", help="stay running and update on an interval")
    w.add_argument("--every", type=int, default=60, help="minutes (default 60)")
    sc = sub.add_parser("schedule", help="install an OS-level auto-update job")
    sc.add_argument("--every", type=int, default=60, help="minutes (default 60)")
    sub.add_parser("unschedule", help="remove the auto-update job")
    sub.add_parser("gui", help="open the graphical manager")
    sub.add_parser("shortcut", help="put a desktop shortcut that opens the graphical manager")
    su = sub.add_parser("self-update", help="check GitHub for a newer wowam and (packaged exe only) install it")
    su.add_argument("--check", action="store_true", help="only report, don't install")
    su.add_argument("--yes", action="store_true", help="don't ask for confirmation")

    if FROZEN and not (argv if argv is not None else sys.argv[1:]):
        argv = ["gui"]  # double-clicking the packaged .exe opens the GUI
    a = ap.parse_args(argv)
    if a.cmd == "gui":  # it reads the config itself, and can offer a way out when the file is damaged
        from wowam_gui import run_gui
        return run_gui()

    try:
        cfg = load_config()
        if a.addons_dir:
            cfg["addons_dir"] = a.addons_dir
        if a.flavor:
            cfg["flavor"] = a.flavor
        if getattr(a, "every", 1) < 1:
            raise WowamError("--every must be at least 1 (minute).")
        if a.cmd == "config":
            if a.api_key_prompt:
                import getpass
                a.api_key = (getpass.getpass("Paste your CurseForge API key (hidden): ") if sys.stdin.isatty()
                             else sys.stdin.readline())
            if a.api_key is not None:
                a.api_key = clean_api_key(a.api_key)
                problem = key_problem(a.api_key) if a.api_key else None
                if problem:  # still saved: the shape check is a guess, and a key may be valid in a format we don't know
                    print(f"Warning: {problem}", file=sys.stderr)
            if a.set_downloads is not None:
                a.set_downloads = clean_downloads_dir(a.set_downloads)
            if a.set_dir is not None:
                a.set_dir = clean_addons_dir(a.set_dir)
            changed = {key: val for key, val in (
                ("api_key", a.api_key), ("addons_dir", a.set_dir), ("downloads_dir", a.set_downloads),
                ("flavor", a.set_flavor), ("channel", a.channel), ("theme", a.theme)) if val is not None}
            if a.deps:
                changed["install_dependencies"] = a.deps == "on"
            if changed:
                # only what was asked for: cfg also holds this run's overrides (the global --addons-dir and
                # --flavor, a key from WOWAM_API_KEY), which must not end up in the file
                set_config_values(**changed)
                cfg.update(changed)
            shown = dict(cfg)
            if shown.get("api_key"):
                shown["api_key"] = shown["api_key"][:6] + "…" + f" ({len(shown['api_key'])} chars)"
            print(f"Config: {CONFIG_PATH}")
            print(json.dumps(shown, indent=2))
            return 0
        if a.cmd == "detect":
            dirs = detect_addons_dirs()
            if not dirs:
                print("No WoW install found in the usual places. Point wowam at it manually:\n"
                      "  wowam config --addons-dir \".../World of Warcraft/_retail_/Interface/AddOns\"")
                return 1
            for d in dirs:
                print(f"{d}    [{flavor_from_path(d) or 'unknown flavor'}]")
            if not cfg.get("addons_dir"):
                for pref in ("_forever_", "_retail_"):
                    pick = [d for d in dirs if pref in d.parts]
                    if len(pick) == 1:
                        cfg["addons_dir"] = str(pick[0]); set_config_values(addons_dir=str(pick[0]))
                        print(f"\nSaved as your AddOns folder: {pick[0]}")
                        break
                else:
                    print("\nPick one with: wowam config --addons-dir PATH")
            return 0
        if a.cmd == "unschedule":
            print(unschedule()); return 0
        if a.cmd == "shortcut":
            print(f"Created {create_shortcut()}"); return 0
        if a.cmd == "self-update":
            info = newer_release()
            if not info:
                print(f"wowam {__version__} is the latest version."); return 0
            print(f"wowam {info['version']} is available (you have {__version__}): {info['page']}")
            if a.check:
                return 0
            if not FROZEN:
                print("You're running from source, so download the new version from the page above."); return 0
            if not a.yes and input("Download and install it now? [y/N] ").strip().lower() not in ("y", "yes"):
                return 0
            apply_self_update(info)
            print("Updated. Start wowam again to use the new version.")
            return 0
        if a.cmd == "flavors":
            for vt in CurseForge(cfg.get("api_key", "")).version_types():
                print(f"{vt['id']:>7}  {vt.get('name', '')}  ({vt.get('slug', '')})")
            return 0
        if a.cmd == "search":
            cf = CurseForge(cfg.get("api_key", ""))
            m = Manager(cfg, log=lambda *_: None) if cfg.get("addons_dir") else None
            flavor = m.flavor if m else FLAVOR_ALIASES.get(str(cfg.get("flavor")), None)
            found = cf.search_any(" ".join(a.term), flavor=flavor)
            _print_mods(found["mods"], m)
            if found["local"]:
                print(f"\n(Your API key can't search by name, so I looked through the {found['scanned']} most "
                      f"popular addons." + (" Less popular ones may be missing: use `wowam browse`, or install by "
                                            "numeric project ID." if found["truncated"] else "") + ")")
            return 0
        if a.cmd == "browse":
            cf = CurseForge(cfg.get("api_key", ""))
            m = Manager(cfg, log=lambda *_: None) if cfg.get("addons_dir") else None
            flavor = m.flavor if m else FLAVOR_ALIASES.get(str(cfg.get("flavor")), None)
            limit, page = max(1, min(a.limit, 50)), max(1, a.page)
            r = cf.browse(a.sort, flavor, limit, (page - 1) * limit)
            _print_mods(r["mods"], m, rank_from=(page - 1) * limit + 1)
            if r["limited"]:
                print("\nYour API key can't browse the full catalogue, so this is CurseForge's short featured "
                      "list for your game version.")
            elif r["more"]:
                print(f"\nMore: wowam browse --sort {a.sort} --page {page + 1}")
            if r["mods"]:
                print("Install one with: wowam install <ID>")
            return 0

        log = (lambda *_: None) if getattr(a, "quiet", False) else print
        m = Manager(cfg, log=log)

        if a.cmd == "install":
            not_installed = 0
            for ref in a.refs:
                try:
                    if a.github or "github.com/" in ref:
                        m.install_github(ref, asset_pattern=a.asset)
                    else:
                        m.install(ref, channel=a.channel)
                except WowamError as e:
                    not_installed += 1
                    print(f"! {e}", file=sys.stderr)
            return 1 if not_installed else 0  # scripts can tell that something wasn't installed
        elif a.cmd == "install-file":
            for path in a.files:
                m.install_local(path, mod_ref=a.mod, delete_zip=a.delete_zip)
        elif a.cmd == "list":
            src = lambda e: e.get("source") or ("manual" if e.get("manual") else "curseforge")
            rows = [[e["name"][:36], (e.get("version") or "")[:40], e.get("release_type") or "?", src(e),
                     "disabled" if e.get("disabled") else ("pinned" if e.get("pinned") else ""), mid]
                    for mid, e in sorted(m.installed.items(), key=lambda kv: kv[1]["name"].lower())]
            print(_fmt_table(rows, ["NAME", "VERSION", "TYPE", "SOURCE", "", "ID"]) if rows else
                  "Nothing installed yet. Try `wowam scan` or `wowam install <slug>`.")
        elif a.cmd == "check":
            pending = m.check_updates()
            if not pending:
                print("Everything is up to date.")
            for p in pending:
                print(m.manual_notice(p) if p["blocked"] else
                      f"{p['entry']['name']}: {p['entry'].get('version')}  →  {p['latest_version']}")
        elif a.cmd == "update":
            _, failed = m.update(a.refs or None)
            return 1 if failed else 0
        elif a.cmd == "remove":
            for ref in a.refs:
                m.remove(ref)
        elif a.cmd in ("enable", "disable"):
            for ref in a.refs:
                m.set_enabled(ref, a.cmd == "enable")
        elif a.cmd in ("pin", "unpin"):
            for ref in a.refs:
                m.set_pinned(ref, a.cmd == "pin")
        elif a.cmd == "scan":
            m.scan()
        elif a.cmd == "watch":
            print(f"Watching for updates every {a.every} min (Ctrl+C to stop).")
            while True:
                try:
                    print(time.strftime("[%H:%M] "), end="")
                    Manager(cfg, log=print).update()
                except WowamError as e:
                    print(f"! {e}")
                time.sleep(a.every * 60)
        elif a.cmd == "schedule":
            print(schedule(a.every))
        return 0
    except WowamError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
