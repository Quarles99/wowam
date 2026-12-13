#!/usr/bin/env bash
cd "$(dirname "$0")"; ROOT="$(cd .. && pwd)"
set -u
export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost
export WOWAM_API_BASE=http://127.0.0.1:8765 WOWAM_API_KEY=TESTKEY WOWAM_GITHUB_API=http://127.0.0.1:8765
export WOWAM_ART_BASE=http://127.0.0.1:8765/art/  # the GUI's Warcraft textures come from the mock too
export XDG_CONFIG_HOME=$(mktemp -d); export WOWAM_CONFIG_DIR="$XDG_CONFIG_HOME/wowam"  # never touch the real config
W="python3 $ROOT/wowam.py"
G=$(mktemp -d); A="$G/World of Warcraft/_retail_/Interface/AddOns"; mkdir -p "$A"
# pre-existing addons: one tagged with a CurseForge id, one untagged, one Blizzard
mkdir -p "$A/OldAddon" "$A/MyLocalHack" "$A/Blizzard_Foo"
printf '## Title: Old\n## Version: 1.0\n## X-Curse-Project-ID: 400\n' > "$A/OldAddon/OldAddon.toc"
printf '## Title: Local\n' > "$A/MyLocalHack/MyLocalHack.toc"

python3 mock_cf.py 8765 & SRV=$!; sleep 1
trap 'kill $SRV 2>/dev/null' EXIT   # never leave the mock server running if the script aborts
pass=0; fail=0
ok(){ if eval "$2"; then echo "PASS  $1"; pass=$((pass+1)); else echo "FAIL  $1"; fail=$((fail+1)); fi; }

$W config --addons-dir "$A" >/dev/null
echo "--- scan";      $W scan
ok "scan adopts tagged addon"           'grep -q "\"400\"" "$A/../wowam-state.json"'
echo "--- install";   $W install https://www.curseforge.com/wow/addons/details
ok "install via URL"                    '[ -f "$A/Details/core.lua" ] && [ -d "$A/Details_Streamer" ]'
ok "dependency auto-installed"          '[ -d "$A/LibDep" ]'
ok "root README ignored"                '[ ! -e "$A/README.txt" ]'
echo "--- list";      $W list
echo "--- check";     $W check
ok "scanned addon flagged for sync"     '$W check | grep -q "Old Addon"'
echo "--- publish 1.1 + 1.2-beta"
curl -s -XPOST localhost:8765/admin/publish -d '{"mod":100,"file":1002}' >/dev/null
curl -s -XPOST localhost:8765/admin/publish -d '{"mod":100,"file":1003}' >/dev/null
echo "--- update";    $W update
ok "updated to latest release (not beta)" 'grep -q "1.1" "$A/Details/Details.toc"'
ok "stale folder from old version removed" '[ ! -d "$A/Details_Streamer" ]'
ok "backup of previous version kept"    '[ -d "$A/../wowam-backup/100/Details_Streamer" ]'
ok "scanned addon synced to real file"  'grep -q "9.9" "$A/OldAddon/OldAddon.toc"'
ok "untracked local addon untouched"    '[ -f "$A/MyLocalHack/MyLocalHack.toc" ]'
ok "second update is a no-op"           '$W update | grep -q "up to date"'
echo "--- beta channel"; $W install details --channel beta
ok "per-addon beta channel"             'grep -q "1.2b" "$A/Details/Details.toc"'
echo "--- pin";  $W pin "Old Addon"
ok "pinned excluded from check"         '! $W check | grep -q "Old Addon"'
echo "--- no-distribution addon"; $W install nodist 2>&1 | tee /tmp/nd.txt
ok "nodist reported clearly"            'grep -q "disabled third-party downloads" /tmp/nd.txt && [ ! -d "$A/NoDist" ]'
echo "--- zip-slip"; $W install evil 2>&1 | tee /tmp/ev.txt
ok "unsafe zip refused"                 'grep -q "unsafe path" /tmp/ev.txt && [ ! -e "$A/../escape.txt" ] && [ ! -d "$A/Evil" ]'
ok "no staging dirs left behind"        '[ -z "$(ls -A "$A/.." | grep "^.wowam-")" ]'
echo "--- manual install (author blocks downloads)"
ok "nodist message tells how to install by hand" 'grep -q "install-file" /tmp/nd.txt && grep -q "curseforge.com/wow/addons/nodist" /tmp/nd.txt'
ok "search flags manual-download addons" '$W search nodist | grep -q "manual"'
mkzip(){ python3 - "$1" "$2" "$3" <<'PY'
import sys, zipfile
out, ver, pid = sys.argv[1:4]
with zipfile.ZipFile(out, "w") as z:
    z.writestr("NoDist/NoDist.toc", f"## Title: NoDist\n## Version: {ver}\n" + (f"## X-Curse-Project-ID: {pid}\n" if pid else ""))
    z.writestr("NoDist/core.lua", f"-- {ver}\n")
PY
}
M=$(mktemp -d); mkzip "$M/3001.zip" 2.0 300
$W install-file "$M/3001.zip"
ok "install-file installs from local zip" 'grep -q "2.0" "$A/NoDist/NoDist.toc"'
ok "file matched to a CurseForge file (no nag)" '$W check | grep -q "up to date"'
ok "list shows it as manual" '$W list | grep NoDist | grep -q manual'
curl -s -XPOST localhost:8765/admin/publish -d '{"mod":300,"file":3002}' >/dev/null
$W check | tee /tmp/mc.txt
ok "check reports manual update + link" 'grep -q "NoDist" /tmp/mc.txt && grep -q "manual download" /tmp/mc.txt && grep -q "curseforge.com/wow/addons/nodist" /tmp/mc.txt'
$W update > /tmp/mu.txt; mu=$?; cat /tmp/mu.txt
ok "update does not fail on manual addon, leaves it alone" '[ $mu -eq 0 ] && grep -q "2.0" "$A/NoDist/NoDist.toc"'
mkzip "$M/3002.zip" 2.1 300; $W install-file "$M/3002.zip"
ok "install-file of new zip updates + backs up" 'grep -q "2.1" "$A/NoDist/NoDist.toc" && [ -d "$A/../wowam-backup/300" ]'
ok "up to date after manual update" '$W check | grep -q "up to date"'
mkzip "$M/renamed.zip" 2.0 300; $W install-file "$M/renamed.zip"
ok "unmatched zip name -> outdated detected via toc version" '$W check | grep -q "NoDist"'
mkzip "$M/other-name.zip" 2.1 300; $W install-file "$M/other-name.zip"
ok "unmatched zip name but current version -> no nag" '$W check | grep -q "up to date"'
cp "$M/3002.zip" "$M/3002(1).zip"; mkzip "$M/3002(1).zip" 2.1 300; $W install-file "$M/3002(1).zip" >/dev/null
ok "browser-renamed duplicate download still matches its file" '$W check | grep -q "up to date"'
curl -s -XPOST localhost:8765/admin/publish -d '{"mod":300,"file":3003}' >/dev/null
mkzip "$M/3003.zip" 2.1-3-gabc 300; $W install-file "$M/3003.zip" >/dev/null
ok "hand-installed alpha newer than the latest release is not flagged" '$W check | grep -q "up to date"'
mkzip "$M/3002.zip" 2.1 300; $W install-file "$M/3002.zip" >/dev/null   # back on the release
mkzip "$M/untagged.zip" 1.0 ""; $W install-file "$M/untagged.zip" 2>&1 | tee /tmp/ut.txt
ok "untagged zip asks for --mod" 'grep -q -- "--mod" /tmp/ut.txt'
$W install-file "$M/untagged.zip" --mod nodist >/dev/null
ok "--mod override works" 'grep -q "1.0" "$A/NoDist/NoDist.toc"'
mkdir -p "$M/u" && mkzip "$M/u/3001.zip" 2.0 ""; $W install-file "$M/u/3001.zip" 2>&1 | tee /tmp/id.txt
ok "untagged zip is identified by its file name" 'grep -q "matches NoDist by file name" /tmp/id.txt'
mkzip "$M/del-ok.zip" 2.0 300; $W install-file "$M/del-ok.zip" >/dev/null
ok "install-file keeps the zip by default" '[ -f "$M/del-ok.zip" ]'
mkzip "$M/del-bad.zip" 1.0 ""; $W install-file "$M/del-bad.zip" --delete-zip >/dev/null 2>&1
ok "--delete-zip keeps a zip that failed to install" '[ -f "$M/del-bad.zip" ]'
mkzip "$M/del-good.zip" 2.0 300; $W install-file "$M/del-good.zip" --delete-zip >/dev/null
ok "--delete-zip removes the zip after a successful install" '[ ! -f "$M/del-good.zip" ] && grep -q "2.0" "$A/NoDist/NoDist.toc"'
mkzip "$M/3002.zip" 2.1 300; python3 test_gui_manual.py "$M/3002.zip" | tee /tmp/gm.txt
ok "GUI Install from file clears the update-available row" 'grep -qE "^(ok|skip)" /tmp/gm.txt'
mkzip "$M/del-good.zip" 2.0 300; $W install-file "$M/del-good.zip" >/dev/null   # back to the old version
python3 test_details.py | tee /tmp/dt0.txt
ok "details: description parser, changelog API, Downloads watcher" 'grep -q "^ok" /tmp/dt0.txt'
python3 test_gui_details.py | tee /tmp/gd.txt
ok "GUI Details window + hand download installs from Downloads" 'grep -qE "^(ok|skip)" /tmp/gd.txt'
mkzip "$M/del-good.zip" 2.0 300; $W install-file "$M/del-good.zip" >/dev/null   # back to the old version
python3 - "$M/site-only.zip" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w") as z:
    z.writestr("NoDist/NoDist.toc", "## Title: NoDist\n## Version: 2.1\n## X-Website: https://www.curseforge.com/wow/addons/nodist\n")
PY
$W install-file "$M/site-only.zip" >/dev/null
ok "no project id: falls back to X-Website slug" 'grep -q "2.1" "$A/NoDist/NoDist.toc"'
echo "--- github source"
$W install --github acme/ghaddon
ok "github install" 'grep -q "v1.0" "$A/GhAddon/GhAddon.toc"'
ok "github listed as github" '$W list | grep -i ghaddon | grep -q github'
ok "github up to date" '! $W check | grep -qi "ghaddon"'
curl -s -XPOST localhost:8765/admin/gh_tag -d '{"repo":"acme/ghaddon","tag":"v1.1"}' >/dev/null
ok "github update detected" '$W check | grep -qi "ghaddon.*v1.1"'
$W update
ok "github update installed + backup (sanitized dir)" 'grep -q "v1.1" "$A/GhAddon/GhAddon.toc" && [ -d "$A/../wowam-backup/gh_acme_ghaddon" ]'
$W install --github acme/ambig 2>&1 | tee /tmp/mz.txt
ok "several zips that can't be told apart -> asks for --asset" 'grep -q -- "--asset" /tmp/mz.txt'
$W install --github acme/ambig --asset one >/dev/null
ok "--asset picks the zip" '$W list | grep -qi "ambig"'
$W remove "gh:acme/ambig" >/dev/null
$W install --github acme/multizip >/dev/null 2>&1
ok "a nolib zip next to the full one is skipped without asking" '$W list | grep -qi multizip'
$W remove "gh:acme/multizip" >/dev/null
$W install --github acme/flavors >/dev/null 2>&1
ok "release.json picks the zip for this game (retail)" 'grep -q "Version: Flav.zip" "$A/Flav/Flav.toc"'
$W remove "gh:acme/flavors" >/dev/null
$W --flavor classic install --github acme/flavors >/dev/null 2>&1
ok "release.json picks the zip for this game (classic)" 'grep -q "Version: Flav-classic.zip" "$A/Flav/Flav.toc"'
$W remove "gh:acme/flavors" >/dev/null
$W install --github acme/nozip 2>&1 | tee /tmp/nz.txt
ok "release without zip explained" 'grep -q "no matching .zip" /tmp/nz.txt'
$W install https://github.com/acme/ghaddon >/dev/null
ok "github.com URL accepted by install" '$W list | grep -ci ghaddon | grep -q 1'
$W remove "gh:acme/ghaddon"
ok "github addon removable" '[ ! -d "$A/GhAddon" ]'
$W install --github Acme/GhAddon >/dev/null   # mixed-case repo, like DeadlyBossMods/DeadlyBossMods
curl -s -XPOST localhost:8765/admin/gh_tag -d '{"repo":"acme/ghaddon","tag":"v1.2"}' >/dev/null
ok "mixed-case github id can be updated by its id (GUI Update selected)" '$W update "gh:Acme/GhAddon" | grep -q "Updated 1" && grep -q "v1.2" "$A/GhAddon/GhAddon.toc"'
$W remove "gh:Acme/GhAddon" >/dev/null
$W install --github acme/ghaddon >/dev/null
python3 - "$M/gh-as-cf.zip" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w") as z:
    z.writestr("GhAddon/GhAddon.toc", "## Title: GhAddon\n## Version: 9\n## X-Curse-Project-ID: 200\n")
PY
$W install-file "$M/gh-as-cf.zip" >/dev/null
ok "replaced github entry is dropped (no double tracking)" '! $W list | grep -q github && $W list | grep -q LibDep'

echo "--- failed swap rolls back"
ok "locked/failed folder swap restores previous version" 'python3 test_rollback.py | grep -q "^ok"'

echo "--- disable / enable"
$W install https://www.curseforge.com/wow/addons/details >/dev/null
$W disable details >/dev/null
ok "disable moves folders out of AddOns"  '[ ! -d "$A/Details" ] && [ -f "$A/../wowam-disabled/100/Details/core.lua" ]'
ok "disabled addon is listed as such"     '$W list | grep -i details | grep -q disabled'
ok "update leaves a disabled addon alone" '$W update >/dev/null; [ ! -d "$A/Details" ]'
$W enable details >/dev/null
ok "enable restores the folders"          '[ -f "$A/Details/core.lua" ] && [ ! -d "$A/../wowam-disabled/100" ]'
ok "enable on an enabled addon is a no-op" '$W enable details >/dev/null && [ -d "$A/Details" ]'
$W disable details >/dev/null
$W remove details >/dev/null
ok "remove works on a disabled addon"     '[ ! -d "$A/Details" ] && [ ! -d "$A/../wowam-disabled/100" ] && ! $W list | grep -qi details'
$W install https://www.curseforge.com/wow/addons/details >/dev/null

echo "--- desktop shortcut"
SC=$(mktemp -d)
python3 -c "import sys; sys.path.insert(0, sys.argv[1]); import wowam; print(wowam.create_shortcut(wowam.Path(sys.argv[2])))" "$ROOT" "$SC"
ok "shortcut file created" '[ -n "$(ls "$SC" | grep -iE "wowam|frogam|wow addon manager")" ]'

echo "--- api key checks"
python3 test_keys.py | tee /tmp/ky.txt
ok "key cleaning and diagnosis (shapes, quotes, truncation)" 'grep -q "^ok" /tmp/ky.txt'
$W config --api-key 'cfc_pat_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef' 2>&1 | tee /tmp/ky2.txt
ok "saving a personal access token warns what it is" 'grep -q "personal access token" /tmp/ky2.txt'
printf '%s\n' '$2a$10$AbCdEfGhIjAbCdEfGhIjAbCdEfGhIjAbCdEfGhIjAbCdEfGhIjKlM' | $W config --api-key-prompt 2>&1 | tee /tmp/ky3.txt
ok "--api-key-prompt keeps a key full of dollar signs intact" 'grep -q "(60 chars)" /tmp/ky3.txt && ! grep -q Warning /tmp/ky3.txt'
$W config --api-key '$2a$10$short' 2>&1 | tee /tmp/ky4.txt
ok "a truncated key is flagged with the quoting advice" 'grep -q "single quotes" /tmp/ky4.txt'
WOWAM_API_KEY=nope $W check 2>&1 | tee /tmp/ky5.txt
ok "a rejected key's error says why" 'grep -q "403" /tmp/ky5.txt && grep -q "doesn.t look like the usual" /tmp/ky5.txt'

echo "--- Warcraft look: art, icons, frog"
python3 test_art.py | tee /tmp/art.txt
ok "image codecs, texture cache, addon icons" 'grep -q "^ok" /tmp/art.txt'
python3 test_gui_art.py | tee /tmp/ga.txt
ok "GUI: Warcraft theme, list icons, frog counter" 'grep -qE "^(ok|skip)" /tmp/ga.txt'
python3 test_gui_menu.py | tee /tmp/gm2.txt
ok "GUI: app icon, toolbar menus, disable/enable" 'grep -qE "^(ok|skip)" /tmp/gm2.txt'
ok "default theme follows the OS (auto)" 'python3 -c "import sys; sys.path.insert(0, sys.argv[1]); import wowam; print(wowam.DEFAULT_CONFIG[\"theme\"])" "$ROOT" | grep -qx auto'

echo "--- theme"
$W config --theme dark >/dev/null
ok "config --theme persists" '$W config | grep -q "\"theme\": \"dark\""'
ok "invalid theme rejected" '! $W config --theme neon 2>/dev/null'

echo "--- downloads folder"
DLD=$(mktemp -d)
$W config --downloads-dir "$DLD" >/dev/null
ok "config --downloads-dir persists" '$W config | grep "\"downloads_dir\"" | grep -q "$(basename "$DLD")"'
ok "missing downloads folder rejected" '! $W config --downloads-dir "$DLD/nope" 2>/dev/null'
$W config --downloads-dir auto >/dev/null
ok "config --downloads-dir auto resets" '$W config | grep -q "\"downloads_dir\": \"\""'
ok "OS dark-mode probe returns a bool" 'python3 -c "import sys; sys.path.insert(0, sys.argv[1]); import wowam; print(wowam.system_prefers_dark())" "$ROOT" | grep -qE "^(True|False)$"'

echo "--- browse"
python3 test_browse.py | tee /tmp/br0.txt
ok "browse logic (sorts, paging, search-less key fallback)" 'grep -q "^ok" /tmp/br0.txt'
$W browse | tee /tmp/br1.txt
ok "browse lists the most popular first, ranked" 'grep -E "^1 +600 " /tmp/br1.txt | grep -q Questie && grep -q "Install one with" /tmp/br1.txt'
ok "browse flags manual-download addons" 'grep -E "NoDist" /tmp/br1.txt | grep -q manual'
$W browse --limit 2 --page 2 | tee /tmp/br2.txt
ok "browse paging continues the ranking" 'grep -E "^3 +400 " /tmp/br2.txt | grep -q "Old Addon" && ! grep -q Questie /tmp/br2.txt'
WOWAM_API_KEY=NOSEARCH $W browse | tee /tmp/br3.txt
ok "browse works for a key that can't search" 'grep -q Questie /tmp/br3.txt && grep -q "short featured" /tmp/br3.txt'
WOWAM_API_KEY=NOSEARCH $W search details 2>&1 | tee /tmp/br4.txt
ok "a key that can't browse either still finds featured addons by name" 'grep -q "Details" /tmp/br4.txt && grep -q "looked through" /tmp/br4.txt'
WOWAM_API_KEY=NOSEARCH $W install no-such-addon 2>&1 | tee /tmp/br5.txt
ok "unknown name explains what was scanned and what to do" 'grep -q "most popular addons I looked through" /tmp/br5.txt && grep -q "numeric project ID" /tmp/br5.txt && grep -q "wowam browse" /tmp/br5.txt'
echo "--- local search (key that can browse but not text-search)"
WOWAM_API_KEY=NOTEXT $W search details 2>&1 | tee /tmp/ls1.txt
ok "search finds addons by scanning the popular catalogue" 'grep -q "Details" /tmp/ls1.txt && grep -q "looked through" /tmp/ls1.txt'
WOWAM_API_KEY=NOTEXT $W install questie 2>&1 | tee /tmp/ls2.txt
ok "install by slug works for such a key" '[ -f "$A/Questie/core.lua" ]'
$W remove questie >/dev/null
WOWAM_API_KEY=NOTEXT $W install no-such-addon 2>&1 | tee /tmp/ls3.txt
ok "such a key gets a clear not-found message" 'grep -q "most popular addons I looked through" /tmp/ls3.txt'
ok "browse rejects an unknown sort" '! $W browse --sort nonsense 2>/dev/null'

echo "--- self-update"
python3 test_selfupdate.py | tee /tmp/su.txt
ok "self-update logic (version compare, throttle, checksum, swap)" 'grep -q "^ok" /tmp/su.txt'
WOWAM_UPDATE_REPO=acme/selfupd $W self-update --check | tee /tmp/su2.txt
ok "self-update --check reports the newer release" 'grep -q "9.9.9 is available" /tmp/su2.txt'
WOWAM_UPDATE_REPO=acme/selfold $W self-update --check | tee /tmp/su3.txt
ok "self-update --check says up to date" 'grep -q "latest version" /tmp/su3.txt'
WOWAM_UPDATE_REPO=acme/selfupd $W self-update | tee /tmp/su4.txt
ok "source install is pointed at the download page" 'grep -q "running from source" /tmp/su4.txt'

echo "--- robustness (damaged files, dead repos, bad input: errors, never tracebacks)"
CF="$WOWAM_CONFIG_DIR/config.json"
R=$(mktemp -d); RA="$R/World of Warcraft/_retail_/Interface/AddOns"; mkdir -p "$RA"
wr(){ python3 "$ROOT/wowam.py" --addons-dir "$RA" "$@"; }
wr config --theme dark >/dev/null
ok "a one-run --addons-dir is not written to the config" '! grep -q "$(basename "$R")" "$CF"'
ok "a key from WOWAM_API_KEY is not written to the config" '! grep -q TESTKEY "$CF"'
(cd "$R" && $W config --addons-dir "World of Warcraft/_retail_/Interface/AddOns" --downloads-dir . >/dev/null)
ok "relative folders are stored as absolute paths" 'python3 -c "
import json, os, sys
c = json.load(open(sys.argv[1], encoding=\"utf-8\"))
sys.exit(0 if os.path.isabs(c[\"addons_dir\"]) and os.path.isabs(c[\"downloads_dir\"]) else 1)" "$CF"'
ok "a missing AddOns folder is rejected" '! $W config --addons-dir "$R/nope" 2>/dev/null'
$W config --addons-dir "$A" --downloads-dir auto >/dev/null
wr install doesnotexist >/dev/null 2>&1; ok "install exits non-zero when nothing was installed" '[ $? -ne 0 ]'
wr install details >/dev/null 2>&1;      ok "install exits zero on success" '[ $? -eq 0 ]'
python3 - "$R/corrupt.zip" <<'PY'
import io, sys, zipfile
b = io.BytesIO()
with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("Trunc/Trunc.toc", "## Title: Trunc\n## X-Curse-Project-ID: 200\n")
    z.writestr("Trunc/core.lua", "y" * 50000)
data = bytearray(b.getvalue())
i = data.find(b"core.lua") + 40
data[i:i + 20] = b"\xff" * 20   # damage the compressed data, as a cut-off download would
open(sys.argv[1], "wb").write(bytes(data))
PY
wr install-file "$R/corrupt.zip" > /tmp/rb1.txt 2>&1; rb=$?; cat /tmp/rb1.txt
ok "a damaged zip is an error, not a crash" '[ $rb -eq 2 ] && grep -q "can.t be unpacked" /tmp/rb1.txt && ! grep -q Traceback /tmp/rb1.txt'
ok "a damaged zip leaves no staging folder" '[ -z "$(ls -A "$RA/.." | grep "^.wowam-")" ]'
wr install --github acme/ghaddon >/dev/null
curl -s -XPOST localhost:8765/admin/publish -d '{"mod":100,"file":1002}' >/dev/null
python3 - "$RA/../wowam-state.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1], encoding="utf-8"))
s["addons"]["gh:acme/gone"] = dict(s["addons"]["gh:acme/ghaddon"], repo="acme/gone", name="Gone", folders=["Gone"])
s["addons"]["100"]["file_id"] = 1001   # so there is a CurseForge update to find
json.dump(s, open(sys.argv[1], "w", encoding="utf-8"))
PY
wr check > /tmp/rb2.txt 2>&1; rb=$?; cat /tmp/rb2.txt
ok "a deleted GitHub repo doesn't hide the other updates" '[ $rb -eq 0 ] && grep -q "Details" /tmp/rb2.txt && grep -q "couldn.t check GitHub" /tmp/rb2.txt'
wr install --github acme/multizip --asset "(" > /tmp/rb3.txt 2>&1
ok "a bad --asset pattern is explained" 'grep -q "not a valid regular expression" /tmp/rb3.txt && ! grep -q Traceback /tmp/rb3.txt'
WOWAM_API_BASE=http://127.0.0.1:8765/art wr flavors > /tmp/rb4.txt 2>&1; rb=$?
ok "a reply that isn't the API's is an error, not a crash" '[ $rb -eq 2 ] && ! grep -q Traceback /tmp/rb4.txt'
ok "watch refuses an interval below a minute" '! wr watch --every 0 2>/dev/null'
echo '{"version": 1}' > "$RA/../wowam-state.json"
wr list > /tmp/rb5.txt 2>&1; ok "a state file without addons starts fresh" 'grep -q "moved aside" /tmp/rb5.txt && ! grep -q Traceback /tmp/rb5.txt'
echo '{broken' > "$RA/../wowam-state.json"
wr list > /tmp/rb6.txt 2>&1; ok "a second corrupt state file is moved aside too" 'grep -q "moved aside" /tmp/rb6.txt && ! grep -q Traceback /tmp/rb6.txt'
cp "$CF" "$R/config.bak"; echo '{broken' > "$CF"
$W list > /tmp/rb7.txt 2>&1; rb=$?
ok "a corrupt config is an error, not a crash" '[ $rb -eq 2 ] && grep -q "Config file is corrupt" /tmp/rb7.txt && ! grep -q Traceback /tmp/rb7.txt'
echo '[1, 2]' > "$CF"; $W list > /tmp/rb8.txt 2>&1
ok "a config that isn't an object is an error too" 'grep -q "Config file is corrupt" /tmp/rb8.txt && ! grep -q Traceback /tmp/rb8.txt'
python3 test_gui_robust.py | tee /tmp/rb9.txt
ok "GUI: damaged config offers a fresh start; a failing callback doesn't freeze it" 'grep -qE "^(ok|skip)" /tmp/rb9.txt'
cp "$R/config.bak" "$CF"
python3 - "$R/src.zip" "$R/src1.zip" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w") as z:   # GitHub "Download ZIP" of a repo holding two addon folders
    z.writestr("Pack-main/README.md", "hi")
    z.writestr("Pack-main/Pack/Pack.toc", "## Title: Pack\n## Version: 1\n## X-Curse-Project-ID: 200\n")
    z.writestr("Pack-main/Pack_Options/Pack_Options.toc", "## Title: Pack options\n")
with zipfile.ZipFile(sys.argv[2], "w") as z:   # ...and of a repo that is the addon folder itself
    z.writestr("Solo-1.2/Solo_Mainline.toc", "## Title: Solo\n## X-Curse-Project-ID: 400\n")
    z.writestr("Solo-1.2/Solo.lua", "")
PY
wr install-file "$R/src.zip" >/dev/null 2>&1
ok "a source zip's wrapper folder is dropped" '[ -f "$RA/Pack/Pack.toc" ] && [ -f "$RA/Pack_Options/Pack_Options.toc" ] && [ ! -e "$RA/Pack-main" ]'
wr install-file "$R/src1.zip" >/dev/null 2>&1
ok "a wrapper folder that is the addon gets its .toc name" '[ -f "$RA/Solo/Solo_Mainline.toc" ] && [ ! -e "$RA/Solo-1.2" ]'
mkdir -p "$R/World of Warcraft/_classic_/Interface/AddOns"
python3 "$ROOT/wowam.py" --addons-dir "$R/World of Warcraft/_classic_/Interface/AddOns" list > /tmp/rb11.txt 2>&1
ok "an unrecognised game folder is called out, not silently retail" 'grep -q "_classic_" /tmp/rb11.txt && grep -q "treated as retail" /tmp/rb11.txt'
python3 test_robust.py | tee /tmp/rb10.txt
ok "remove and replace are all-or-nothing when a folder is locked" 'grep -q "^ok" /tmp/rb10.txt'

echo "--- remove"; $W remove libdep
ok "remove deletes folders"             '[ ! -d "$A/LibDep" ]'
echo "--- bad key"; WOWAM_API_KEY=nope $W check 2>&1 | tee /tmp/bk.txt
ok "bad key -> clear error"             'grep -q "403" /tmp/bk.txt'
echo "--- search"; $W search details
echo "--- flavors"; $W flavors
echo "--- detect (fake Lutris prefix)"
mkdir -p "$XDG_CONFIG_HOME/h/Games/battlenet/drive_c/Program Files (x86)/World of Warcraft/_retail_/Interface/AddOns"
HOME="$XDG_CONFIG_HOME/h" $W detect | tee /tmp/dt.txt
ok "detects Lutris install"             'grep -q "_retail_/Interface/AddOns" /tmp/dt.txt'

kill $SRV; echo; echo "$pass passed, $fail failed"
