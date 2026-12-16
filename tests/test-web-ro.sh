#!/usr/bin/env bash
# Tests for web/vika-audio-web.py: read-only media (USB card mounted ro,
# read-only folders, another filesystem). No root, no MPD, no network.
#
# The "USB card" is imitated with a 0555 folder (permissions) and a folder
# whose st_dev is spoofed by patching os.stat/os.lstat in-process (other FS).
# From root the 0555 imitation does not block writes, so the test SKIPs.
set -u

TEST_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$TEST_DIR/.." && pwd)
# shellcheck source=lib/helpers.sh
. "$TEST_DIR/lib/helpers.sh"

printf '\n[test-web-ro]\n'

if [[ $(id -u) -eq 0 ]]; then
    t_skip "root: 0555 does not block writes, read-only imitation not reliable"
    exit 0
fi

tmp=$(t_new_tmp)
media="$tmp/media"
mkdir -p "$media/music" "$media/usb/book" "$media/usb2" "$tmp/pl" "$tmp/state"

t_touch "$media/music/a.mp3"
t_touch "$media/music/b.mp3"
t_touch "$media/usb/book/01.mp3"
t_touch "$media/usb/book/02.mp3"
t_touch "$media/usb2/x.mp3"

# Fake mpc: records every call, answers status/current like the real one.
stub="$tmp/mpc"
log="$tmp/mpc.log"
: > "$log"
cat > "$stub" <<'STUB'
#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
with open(os.environ["VIKA_TEST_MPC_LOG"], "a") as f:
    f.write(" ".join(a) + "\n")
cmd = a[-1] if a else ""
if cmd == "status":
    print("usb/book/02.mp3\n[playing] #2/3   0:10/3:00 (5%)\nvolume:100%   repeat: off")
elif cmd == "current":
    print("usb/book/02.mp3")
elif cmd == "playlist":
    print("1\tusb/book/01.mp3\n2\tusb/book/02.mp3\n3\tusb/book/03.mp3")
STUB
chmod +x "$stub"

export VIKA_MEDIA_DIR="$media"
export VIKA_PLAYLIST_DIR="$tmp/pl"
export VIKA_STATE_DIR="$tmp/state"
export VIKA_MPC="$stub"
export VIKA_MPD_SOCK="$tmp/no.sock"
export VIKA_TEST_MPC_LOG="$log"

# chmod 0555 = "read-only filesystem" imitation; the second folder gets a
# spoofed st_dev (other FS) by the Python harness below.
chmod 0555 "$media/usb/book" "$media/usb"
trap 'chmod -R u+w -- "$media" 2>/dev/null; rm -rf -- "$tmp"' EXIT

python3 - "$REPO_ROOT/web/vika-audio-web.py" "$media" "$tmp" <<'PY'
import importlib.util, os, sys

web, media, tmp = sys.argv[1], sys.argv[2], sys.argv[3]
log = os.path.join(tmp, "mpc.log")
base_media = os.path.realpath(media)
other_fs = os.path.join(base_media, "usb2")

_real_stat, _real_lstat = os.stat, os.lstat
_KEYS = ("st_atime", "st_mtime", "st_ctime", "st_atime_ns", "st_mtime_ns",
         "st_ctime_ns", "st_blksize", "st_blocks", "st_rdev")

def _spoof(fn):
    def w(p, *a, **k):
        st = fn(p, *a, **k)
        if isinstance(p, (str, bytes, os.PathLike)):
            sp = os.path.abspath(os.fsdecode(p))
            if sp == other_fs or sp.startswith(other_fs + os.sep):
                lst = list(st)
                lst[2] = st.st_dev + 1
                st = os.stat_result(lst, {x: getattr(st, x) for x in _KEYS if hasattr(st, x)})
        return st
    return w

os.stat, os.lstat = _spoof(_real_stat), _spoof(_real_lstat)

fails = []
def ok(cond, msg):
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    if not cond:
        fails.append(msg)

spec = importlib.util.spec_from_file_location("vap_web", web)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

def refused(label, fn, *args):
    try:
        fn(*args)
    except m.ApiError as e:
        ok(400 <= e.status < 500, "%s: отказ %d «%s»" % (label, e.status, e.msg))
        return
    except Exception as e:
        ok(False, "%s: вместо отказа %s: %s" % (label, type(e).__name__, e))
        return
    ok(False, "%s: операция выполнена, а отказа не было" % label)

def copied():
    n = 0
    for root, dirs, files in os.walk(os.path.join(base_media, ".trash")):
        n += sum(1 for f in files if f.endswith(".mp3")) + dirs.count("book")
    return n

open(log, "w").close()
refused("track/trash трека с флешки", m.op_track_trash, {"path": "usb/book/02.mp3"})
first = [ln.split()[:1] for ln in open(log).read().splitlines()]
ok(not any(c in (["next"], ["stop"], ["pause"]) for c in first),
   "track/trash: отказ до mpc next/stop/pause")
refused("delete папки с флешки", m.op_delete, "usb/book")
refused("move файла с флешки у корень", m.op_move, "usb/book/01.mp3", "")
refused("delete файла с другой ФС", m.op_delete, "usb2/x.mp3")
refused("move файла с другой ФС у music", m.op_move, "usb2/x.mp3", "music")
refused("rename файла с флешки", m.op_rename, "usb/book/01.mp3", "n.mp3")
refused("mkdir в папке с флешки", m.op_mkdir, "usb/book", "newdir")
ok(copied() == 0, "у .trash ничего не скопировано (найдено %d)" % copied())
ok(not os.path.exists(os.path.join(base_media, "01.mp3")), "move: у цели не осталось копии")
ok(all(os.path.exists(os.path.join(base_media, r)) for r in
       ("usb/book/01.mp3", "usb/book/02.mp3", "usb2/x.mp3")), "оригиналы на месте")

lst = m.op_list("")
dirs = {d["name"]: d for d in lst["dirs"]}
ok(bool(dirs.get("usb", {}).get("ro")), "op_list: папка usb помечена ro")
ok(bool(dirs.get("usb2", {}).get("ro")), "op_list: папка usb2 (другая ФС) помечена ro")
ok(not dirs.get("music", {}).get("ro"), "op_list: папка music не помечена ro")
ok(not lst.get("ro"), "op_list: текущая папка (корень) не ro")
ro_usb = m.op_list("usb")
ok(bool(ro_usb.get("ro")), "op_list: «ro» текущей папки usb = true")

try:
    r = m.op_delete("music/a.mp3")
    ok(bool(r.get("ok")) and not os.path.exists(os.path.join(base_media, "music/a.mp3")),
       "регрессия: 🗑 music/a.mp3 в корзину работает")
except Exception as e:
    ok(False, "регрессия: 🗑 music/a.mp3 — %s: %s" % (type(e).__name__, e))
try:
    r = m.op_move("music/b.mp3", "")
    ok(bool(r.get("ok")) and os.path.exists(os.path.join(base_media, "b.mp3")),
       "регрессия: ➡ music/b.mp3 в корень работает")
except Exception as e:
    ok(False, "регрессия: ➡ music/b.mp3 — %s: %s" % (type(e).__name__, e))

os.stat, os.lstat = _real_stat, _real_lstat
if fails:
    print("  FAIL  итого %d" % len(fails))
    sys.exit(1)
print("  всё ok")
PY
rc=$?
chmod -R u+w -- "$tmp" 2>/dev/null
rm -rf -- "$tmp"
trap - EXIT
t_rc "python-часть: запреты и ro-флаги" 0 "$rc"

t_end
