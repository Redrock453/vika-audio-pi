#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Vika Audio — веб-редактор файлов и плейлистов (только локальная сеть).

Только стандартная библиотека Python 3.13. Все пути ограничены
/home/vika/media и каталогом плейлистов MPD.
"""
import errno
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, quote

MEDIA = os.path.realpath(os.environ.get("VIKA_MEDIA_DIR", "/home/vika/media"))
PLDIR = os.path.realpath(os.environ.get("VIKA_PLAYLIST_DIR", "/var/lib/vika-audio/playlists"))
PORT = int(os.environ.get("VIKA_WEB_PORT", "8080"))
BIND = os.environ.get("VIKA_WEB_BIND", "0.0.0.0")
MPC = os.environ.get("VIKA_MPC", "mpc")
MPD_SOCK = os.environ.get("VIKA_MPD_SOCK", "/run/vika-audio/mpd.sock")
TRASH_NAME = ".trash"
TRASH = os.path.join(MEDIA, TRASH_NAME)
MAX_JSON = 4 * 1024 * 1024
CHUNK = 256 * 1024

_lock = threading.RLock()
_upd_lock = threading.Lock()
_upd_timer = None
_upd_last = {"ok": None, "at": None}


class ApiError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status
        self.msg = msg


# ---------------------------------------------------------------- paths
def norm_rel(rel):
    if rel is None:
        rel = ""
    if not isinstance(rel, str):
        raise ApiError(400, "Неверный путь")
    rel = unicodedata.normalize("NFC", rel)
    if rel.startswith("/"):
        raise ApiError(400, "Неверный путь")
    rel = rel.strip("/")
    if rel == "":
        return ""
    if "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise ApiError(400, "Неверный путь")
    parts = rel.split("/")
    for p in parts:
        if p in ("", ".", ".."):
            raise ApiError(400, "Неверный путь")
    return "/".join(parts)


def _inside(root, real):
    return real == root or real.startswith(root + os.sep)


def _other_fs(path):
    """True, якщо path лежить на іншій файловій системі, ніж медіатека."""
    try:
        return os.lstat(path).st_dev != os.stat(MEDIA).st_dev
    except OSError:
        return True


def _writable(path):
    """True, якщо на path можна писати (права й read-only ФС)."""
    return os.access(path, os.W_OK)


def _ro_dir(path):
    """Тека недоступна на запис: інша ФС або немає W_OK (права/ro-ФС)."""
    return _other_fs(path) or not _writable(path)


def _require_writable_dir(path, what="Папка"):
    """Відмова 400/403, якщо в path не можна писати (флешка/ro-ФС/права)."""
    if _other_fs(path):
        raise ApiError(403, f"{what} на іншій файловій системі — змінювати не можна")
    if not _writable(path):
        raise ApiError(403, f"{what} недоступна на запис (read-only)")


def _require_removable(full, rel=""):
    """Джерело для 🗑/➡: повинно бути на тій самій ФС і в доступній на запис теці."""
    if _other_fs(full):
        raise ApiError(403, f"«{rel or os.path.basename(full)}» на іншій файловій системі "
                            f"— змінювати не можна")
    parent = os.path.dirname(full) or MEDIA
    if not _writable(parent):
        raise ApiError(403, f"Папка «{rel or os.path.basename(full)}» недоступна на запис "
                            f"(read-only)")


def media_path(rel, allow_trash=False, must_exist=True):
    rel = norm_rel(rel)
    if rel and rel.split("/")[0] == TRASH_NAME and not allow_trash:
        raise ApiError(403, "Корзина доступна только через вкладку «Корзина»")
    full = os.path.join(MEDIA, rel) if rel else MEDIA
    # walk components: no symlinks allowed anywhere on the way
    cur = MEDIA
    for p in (rel.split("/") if rel else []):
        cur = os.path.join(cur, p)
        if os.path.islink(cur):
            raise ApiError(403, "Символические ссылки не поддерживаются")
    real = os.path.realpath(full)
    if not _inside(MEDIA, real):
        raise ApiError(403, "Путь вне медиатеки")
    if must_exist and not os.path.lexists(full):
        raise ApiError(404, "Не найдено: " + rel)
    return full, rel


def check_name(name):
    if not isinstance(name, str):
        raise ApiError(400, "Неверное имя")
    name = unicodedata.normalize("NFC", name).strip()
    if (not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name
            or name.startswith(TRASH_NAME) or len(name.encode("utf-8")) > 240):
        raise ApiError(400, "Неверное имя")
    return name


def playlist_file(name):
    name = check_name(name)
    if name.endswith(".m3u"):
        name = name[:-4]
    if not name:
        raise ApiError(400, "Неверное имя плейлиста")
    full = os.path.join(PLDIR, name + ".m3u")
    if os.path.islink(full) or not _inside(PLDIR, os.path.realpath(full)):
        raise ApiError(403, "Неверный плейлист")
    return full, name


def rel_of(full):
    r = os.path.relpath(full, MEDIA)
    return "" if r == "." else r


# ---------------------------------------------------------------- mpc
def mpc(*args, timeout=30):
    env = dict(os.environ, MPD_HOST=MPD_SOCK)
    try:
        p = subprocess.run([MPC, *args], env=env, capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:  # noqa
        return 1, str(e)


def _do_update():
    rc, _ = mpc("update", "--wait", timeout=600)
    if rc != 0:
        rc, _ = mpc("update", timeout=120)
    _upd_last["ok"] = rc == 0
    _upd_last["at"] = time.strftime("%H:%M:%S")


def schedule_update():
    """Debounced mpc update so bulk uploads trigger one rescan."""
    global _upd_timer
    with _upd_lock:
        if _upd_timer is not None:
            _upd_timer.cancel()
        _upd_timer = threading.Timer(2.0, _run_update)
        _upd_timer.daemon = True
        _upd_timer.start()


def _run_update():
    global _upd_timer
    with _upd_lock:
        _upd_timer = None
    _do_update()


def flush_update():
    global _upd_timer
    with _upd_lock:
        if _upd_timer is not None:
            _upd_timer.cancel()
            _upd_timer = None
            threading.Thread(target=_do_update, daemon=True).start()


# ---------------------------------------------------------------- playlist refs
def list_playlists():
    out = []
    try:
        names = sorted(os.listdir(PLDIR))
    except FileNotFoundError:
        names = []
    for n in names:
        if not n.endswith(".m3u") or n.startswith("."):
            continue
        full = os.path.join(PLDIR, n)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        try:
            tracks = read_playlist(n)
        except Exception:
            tracks = []
        st = os.stat(full)
        out.append({"name": n[:-4], "count": len(tracks), "mtime": int(st.st_mtime)})
    return out


def read_playlist(name):
    full, _ = playlist_file(name)
    if not os.path.isfile(full):
        raise ApiError(404, "Плейлист не найден")
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    tracks = []
    for ln in lines:
        ln = ln.strip("\r")
        if not ln.strip() or ln.startswith("#"):
            continue
        tracks.append(ln.strip())
    return tracks


def write_playlist(name, tracks):
    full, name = playlist_file(name)
    clean = []
    for t in tracks:
        if not isinstance(t, str):
            raise ApiError(400, "Неверный трек")
        t = t.strip()
        if not t:
            continue
        if t.startswith("/") or "\x00" in t or "\n" in t or ".." in t.split("/"):
            raise ApiError(400, "Неверный путь трека: " + t)
        clean.append(t)
    tmp = os.path.join(PLDIR, "." + name + ".m3u.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("".join(t + "\n" for t in clean))
    os.chmod(tmp, 0o640)
    os.replace(tmp, full)
    return name, len(clean)


def update_refs(old_rel, new_rel):
    """Rename/move: rewrite playlist entries pointing at old_rel (or inside it)."""
    changed = []
    for pl in list_playlists():
        tracks = read_playlist(pl["name"])
        new = []
        hit = False
        for t in tracks:
            if t == old_rel or t.startswith(old_rel + "/"):
                t = new_rel + t[len(old_rel):]
                hit = True
            new.append(t)
        if hit:
            write_playlist(pl["name"], new)
            changed.append(pl["name"])
    return changed


# ---------------------------------------------------------------- trash
def trash_index_path():
    return os.path.join(TRASH, "index.json")


def trash_index():
    try:
        with open(trash_index_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_trash_index(idx):
    tmp = trash_index_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1)
    os.replace(tmp, trash_index_path())


def ensure_trash():
    os.makedirs(TRASH, mode=0o750, exist_ok=True)


def to_trash(src, kind, orig):
    ensure_trash()
    idx = trash_index()
    tid = time.strftime("%Y%m%d-%H%M%S") + "-%04d" % (int(time.time() * 10000) % 10000)
    while tid in idx or os.path.exists(os.path.join(TRASH, tid)):
        tid += "x"
    dst_dir = os.path.join(TRASH, tid)
    os.makedirs(dst_dir, mode=0o750)
    shutil.move(src, os.path.join(dst_dir, os.path.basename(src)))
    idx[tid] = {"kind": kind, "orig": orig, "name": os.path.basename(src),
                "at": time.strftime("%Y-%m-%d %H:%M")}
    save_trash_index(idx)
    return tid


def tree_size(path):
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


# ---------------------------------------------------------------- operations
def op_list(rel):
    full, rel = media_path(rel)
    if not os.path.isdir(full):
        raise ApiError(400, "Это не папка")
    dirs, files = [], []
    with os.scandir(full) as it:
        for e in it:
            if rel == "" and e.name == TRASH_NAME:
                continue
            if e.name.startswith(".upload-"):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            item = {"name": e.name, "mtime": int(st.st_mtime)}
            if stat.S_ISDIR(st.st_mode):
                try:
                    item["count"] = sum(1 for n in os.listdir(e.path) if not n.startswith("."))
                except OSError:
                    item["count"] = 0
                dirs.append(item)
            elif stat.S_ISREG(st.st_mode):
                item["size"] = st.st_size
                item["audio"] = is_audio(e.name)
                files.append(item)
    key = lambda x: x["name"].casefold()
    dirs.sort(key=key)
    files.sort(key=key)
    for d in dirs:
        d["ro"] = _ro_dir(os.path.join(full, d["name"]))
    du = shutil.disk_usage(MEDIA)
    return {"path": rel, "dirs": dirs, "files": files, "ro": _ro_dir(full),
            "disk": {"free": du.free, "total": du.total, "used": du.used},
            "update": _upd_last}


def op_mkdir(rel, name):
    parent, prel = media_path(rel)
    name = check_name(name)
    if prel == "" and name == TRASH_NAME:
        raise ApiError(400, "Неверное имя")
    _require_writable_dir(parent)
    new = os.path.join(parent, name)
    if os.path.lexists(new):
        raise ApiError(409, "Уже существует: " + name)
    try:
        os.mkdir(new, 0o750)
    except OSError as e:
        raise ApiError(403, "Нельзя создать папку: " + (e.strerror or str(e)))
    return {"ok": True, "path": (prel + "/" if prel else "") + name}


def _check_dest_free(dst):
    if os.path.lexists(dst):
        raise ApiError(409, "Уже существует: " + os.path.basename(dst))


def op_rename(rel, name):
    full, rel = media_path(rel)
    if rel == "":
        raise ApiError(400, "Корень переименовать нельзя")
    name = check_name(name)
    parent_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
    if parent_rel == "" and name == TRASH_NAME:
        raise ApiError(400, "Неверное имя")
    dst = os.path.join(os.path.dirname(full), name)
    if dst == full:
        return {"ok": True, "path": rel}
    _require_removable(full, rel)
    _check_dest_free(dst)
    try:
        os.rename(full, dst)
    except OSError as e:
        raise ApiError(403, "Нельзя переименовать: " + (e.strerror or str(e)))
    new_rel = (parent_rel + "/" if parent_rel else "") + name
    changed = update_refs(rel, new_rel)
    schedule_update()
    return {"ok": True, "path": new_rel, "playlists": changed}


def op_move(rel, dest):
    full, rel = media_path(rel)
    if rel == "":
        raise ApiError(400, "Корень переместить нельзя")
    dfull, drel = media_path(dest)
    if not os.path.isdir(dfull):
        raise ApiError(400, "Цель не папка")
    if dfull == full or dfull.startswith(full + os.sep):
        raise ApiError(400, "Нельзя переместить папку в саму себя")
    if os.path.dirname(full) == dfull:
        return {"ok": True, "path": rel}
    _require_removable(full, rel)
    _require_writable_dir(dfull, "Папка назначения")
    dst = os.path.join(dfull, os.path.basename(full))
    _check_dest_free(dst)
    try:
        shutil.move(full, dst)
    except OSError as e:
        raise ApiError(403, "Нельзя переместить: " + (e.strerror or str(e)))
    new_rel = (drel + "/" if drel else "") + os.path.basename(full)
    changed = update_refs(rel, new_rel)
    schedule_update()
    return {"ok": True, "path": new_rel, "playlists": changed}


def op_delete(rel):
    full, rel = media_path(rel)
    if rel == "":
        raise ApiError(400, "Корень удалить нельзя")
    _require_removable(full, rel)
    with _lock:
        tid = to_trash(full, "media", rel)
    schedule_update()
    return {"ok": True, "trash_id": tid}


def op_trash_list():
    ensure_trash()
    idx = trash_index()
    items = []
    for tid, meta in idx.items():
        p = os.path.join(TRASH, tid, meta["name"])
        if not os.path.lexists(p):
            continue
        items.append({"id": tid, "kind": meta["kind"], "orig": meta["orig"],
                      "name": meta["name"], "at": meta["at"],
                      "dir": os.path.isdir(p), "size": tree_size(p)})
    items.sort(key=lambda x: x["id"], reverse=True)
    return {"items": items}


def op_trash_restore(tid):
    if not isinstance(tid, str) or not re.fullmatch(r"[0-9x-]{10,40}", tid):
        raise ApiError(400, "Неверный id")
    with _lock:
        idx = trash_index()
        meta = idx.get(tid)
        if not meta:
            raise ApiError(404, "Не найдено в корзине")
        src = os.path.join(TRASH, tid, meta["name"])
        if meta["kind"] == "playlist":
            dst, _ = playlist_file(meta["name"])
        else:
            dst, _ = media_path(meta["orig"], must_exist=False)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
        _check_dest_free(dst)
        shutil.move(src, dst)
        shutil.rmtree(os.path.join(TRASH, tid), ignore_errors=True)
        del idx[tid]
        save_trash_index(idx)
    schedule_update()
    return {"ok": True}


def op_trash_empty():
    with _lock:
        ensure_trash()
        for n in os.listdir(TRASH):
            p = os.path.join(TRASH, n)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.unlink(p)
    return {"ok": True}


def op_upload(dirrel, name, rfile, length):
    parent, prel = media_path(dirrel)
    if not os.path.isdir(parent):
        raise ApiError(400, "Это не папка")
    name = check_name(name)
    if name.startswith("."):
        raise ApiError(400, "Имя не может начинаться с точки")
    _require_writable_dir(parent)
    dst = os.path.join(parent, name)
    if os.path.lexists(dst):
        raise ApiError(409, "Уже существует: " + name)
    du = shutil.disk_usage(MEDIA)
    if length > du.free - 50 * 1024 * 1024:
        raise ApiError(507, "Недостаточно места на диске")
    tmp = os.path.join(parent, ".upload-%d-%d" % (os.getpid(), threading.get_ident()))
    got = 0
    try:
        with open(tmp, "wb") as f:
            while got < length:
                chunk = rfile.read(min(CHUNK, length - got))
                if not chunk:
                    raise ApiError(400, "Загрузка прервана")
                f.write(chunk)
                got += len(chunk)
        with _lock:
            if os.path.lexists(dst):
                raise ApiError(409, "Уже существует: " + name)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dst)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    schedule_update()
    return {"ok": True, "path": (prel + "/" if prel else "") + name, "size": got}


def op_playlist_delete(name):
    full, name = playlist_file(name)
    if not os.path.isfile(full):
        raise ApiError(404, "Плейлист не найден")
    with _lock:
        tid = to_trash(full, "playlist", name + ".m3u")
    schedule_update()
    return {"ok": True, "trash_id": tid}


def op_playlist_play(name, pos=None):
    full, name = playlist_file(name)
    if not os.path.isfile(full):
        raise ApiError(404, "Плейлист не найден")
    if pos is not None:
        try:
            pos = int(pos)
        except Exception:
            raise ApiError(400, "Неверная позиция")
        if pos < 0 or pos >= max(1, len(read_playlist(name))):
            raise ApiError(400, "Неверная позиция")
    flush_update()
    mpc("update", "--wait", timeout=300)
    rc1, o1 = mpc("clear")
    rc2, o2 = mpc("load", name)
    if rc2 != 0:
        raise ApiError(500, "mpc load: " + o2)
    rc3, o3 = mpc("play", str(pos + 1)) if pos is not None else mpc("play")
    return {"ok": rc3 == 0, "out": o3, "player": player_state()}


def op_playlist_append(name):
    """Append a saved playlist to the end of the queue; playback is not changed."""
    full, name = playlist_file(name)
    if not os.path.isfile(full):
        raise ApiError(404, "Плейлист не найден")
    if not read_playlist(name):
        raise ApiError(400, "Плейлист пуст")
    before = len(_queue_items())
    rc, out = mpc("load", name)
    if rc != 0:
        raise ApiError(500, "mpc load: " + out)
    after = len(_queue_items())
    return {"ok": True, "added": max(0, after - before), "count": after, "player": player_state()}


# ---------------------------------------------------------------- player
AUDIO_EXT = {"mp3", "flac", "ogg", "oga", "opus", "m4a", "m4b", "aac", "wav", "wave",
             "aif", "aiff", "wma", "wv", "ape"}
STATE_DIR = os.path.realpath(os.environ.get("VIKA_STATE_DIR", "/var/lib/vika-audio/state"))
BOOT_FILE = os.path.join(STATE_DIR, "boot-playlist")


def is_audio(name):
    return "." in name and name.rsplit(".", 1)[1].lower() in AUDIO_EXT


def folder_tracks(rel):
    full, rel = media_path(rel)
    if not os.path.isdir(full):
        raise ApiError(400, "Это не папка")
    out = []
    for root, dirs, files in os.walk(full):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not os.path.islink(os.path.join(root, d))]
        for f in files:
            fp = os.path.join(root, f)
            if f.startswith(".") or os.path.islink(fp) or not os.path.isfile(fp) or not is_audio(f):
                continue
            if os.path.getsize(fp) == 0:  # empty files are not in the MPD DB; mpc add would fail
                continue
            out.append(rel_of(fp))
    out.sort(key=lambda x: x.encode("utf-8"))
    return out


def mpc_add_many(tracks):
    """Add tracks; returns how many were added. Tracks MPD refuses (not in DB,
    unreadable) are skipped one by one instead of failing the whole folder."""
    added = 0
    for i in range(0, len(tracks), 40):
        chunk = tracks[i:i + 40]
        rc, out = mpc("add", *chunk)
        if rc == 0:
            added += len(chunk)
            continue
        mpc("update", "--wait", timeout=300)
        for t in chunk:
            rc, out = mpc("add", t)
            if rc == 0:
                added += 1
    if tracks and added == 0:
        raise ApiError(500, "Не удалось добавить ни одного трека")
    return added


def player_state():
    rc, st = mpc("status")
    if rc != 0:
        return {"state": "unavailable", "error": st}
    res = {"state": "stopped", "file": "", "title": "", "pos": 0, "len": 0,
           "elapsed": "", "duration": "", "volume": None}
    m = re.search(r"\[(playing|paused)\]\s+#(\d+)/(\d+)\s+([\d:]+)/([\d:]+)", st)
    if m:
        res.update(state=m.group(1), pos=int(m.group(2)), len=int(m.group(3)),
                   elapsed=m.group(4), duration=m.group(5))
        _, cur = mpc("-f", "%file%", "current")
        res["file"] = cur.splitlines()[0] if cur else ""
    else:
        _, q = mpc("-f", "%file%", "playlist")
        res["len"] = len([x for x in q.splitlines() if x.strip()]) if q else 0
    v = re.search(r"volume:\s*(\d+)", st)
    if v:
        res["volume"] = int(v.group(1))
    f = res["file"]
    res["title"] = os.path.splitext(os.path.basename(f))[0] if f else ""
    return res


def op_play_file(rel):
    full, rel = media_path(rel)
    if not os.path.isfile(full):
        raise ApiError(400, "Это не файл")
    if not is_audio(os.path.basename(full)):
        raise ApiError(400, "Это не аудиофайл")
    if os.path.getsize(full) == 0:
        raise ApiError(400, "Файл пустой (0 байт), играть нечего")
    mpc("clear")
    mpc_add_many([rel])
    rc, out = mpc("play")
    if rc != 0:
        raise ApiError(500, "mpc play: " + out)
    return {"ok": True, "player": player_state()}


def op_play_folder(rel):
    tracks = folder_tracks(rel)
    if not tracks:
        raise ApiError(400, "В папке нет аудиофайлов")
    mpc("clear")
    mpc_add_many(tracks)
    rc, out = mpc("play")
    if rc != 0:
        raise ApiError(500, "mpc play: " + out)
    return {"ok": True, "count": len(tracks), "player": player_state()}


def op_enqueue(rel):
    full, rel = media_path(rel)
    if os.path.isdir(full):
        tracks = folder_tracks(rel)
    else:
        if not is_audio(os.path.basename(full)):
            raise ApiError(400, "Это не аудиофайл")
        tracks = [rel]
    if not tracks:
        raise ApiError(400, "Нет аудиофайлов")
    mpc_add_many(tracks)
    return {"ok": True, "count": len(tracks)}


def _queue_items():
    rc, out = mpc("-f", "%position%\t%file%", "playlist")
    if rc != 0:
        raise ApiError(500, "mpc playlist: " + out)
    items = []
    for ln in out.splitlines():
        if "\t" not in ln:
            continue
        pos, f = ln.split("\t", 1)
        try:
            pos = int(pos)
        except ValueError:
            continue
        items.append({"pos": pos, "path": f, "title": os.path.splitext(os.path.basename(f))[0]})
    return items


def op_queue_list():
    items = _queue_items()
    st = player_state()
    cur = st.get("pos") if st.get("state") in ("playing", "paused") else 0
    return {"items": items, "current": cur or 0, "state": st.get("state"), "player": st}


def _qpos(v, n):
    try:
        pos = int(v)
    except Exception:
        raise ApiError(400, "Неверная позиция")
    if pos < 1 or pos > n:
        raise ApiError(400, "Нет такого трека в очереди")
    return pos


def op_queue_play(pos):
    n = len(_queue_items())
    pos = _qpos(pos, n)
    rc, out = mpc("play", str(pos))
    if rc != 0:
        raise ApiError(500, "mpc play: " + out)
    return {"ok": True, "player": player_state()}


def op_queue_remove(body):
    items = _queue_items()
    if body.get("current"):
        st = player_state()
        if st.get("state") not in ("playing", "paused") or not st.get("pos"):
            raise ApiError(400, "Сейчас ничего не играет")
        pos = st["pos"]
    else:
        pos = _qpos(body.get("pos"), len(items))
    if pos < 1 or pos > len(items):
        raise ApiError(400, "Нет такого трека в очереди")
    path = body.get("path")
    if path and items[pos - 1]["path"] != path:
        raise ApiError(409, "Очередь изменилась, обновите страницу")
    removed = items[pos - 1]["path"]
    rc, out = mpc("del", str(pos))
    if rc != 0:
        raise ApiError(500, "mpc del: " + out)
    return {"ok": True, "removed": removed, "pos": pos, "player": player_state()}



def op_track_trash(body):
    """Move one audio file to the app trash (Корзина), drop it from the MPD queue
    and refresh the MPD database for its folder. If it is the current track,
    skip to the next one first."""
    full, rel = media_path(body.get("path", ""))
    if rel == "" or not os.path.isfile(full):
        raise ApiError(400, "Это не файл")
    if not is_audio(os.path.basename(full)):
        raise ApiError(400, "Это не аудиофайл")
    _require_removable(full, rel)
    st = player_state()
    was_current = st.get("file") == rel and st.get("state") in ("playing", "paused")
    skipped = False
    if was_current:
        if st.get("pos") and st.get("len") and st["pos"] < st["len"]:
            mpc("next")
            if st["state"] == "paused":
                mpc("pause")  # keep paused if it was paused
            skipped = True
        else:
            mpc("stop")
    with _lock:
        tid = to_trash(full, "media", rel)
    removed = 0
    for it in reversed(_queue_items()):
        if it["path"] == rel:
            rc, _ = mpc("del", str(it["pos"]))
            if rc == 0:
                removed += 1
    parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
    if parent:
        mpc("update", parent)
    else:
        mpc("update")
    schedule_update()
    return {"ok": True, "trash_id": tid, "path": rel, "removed_from_queue": removed,
            "skipped": skipped, "player": player_state()}


def _mpd_quote(v):
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mpd_command(line, timeout=15):
    """Send one command over the MPD unix socket; returns response lines."""
    import socket
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(MPD_SOCK)
        f = s.makefile("rw", encoding="utf-8", errors="replace", newline="\n")
        f.readline()
        f.write(line + "\n")
        f.flush()
        out = []
        for ln in f:
            ln = ln.rstrip("\n")
            if ln == "OK":
                return out
            if ln.startswith("ACK"):
                raise ApiError(500, "MPD: " + ln)
            out.append(ln)
        return out
    finally:
        s.close()


SEARCH_MAX = 200


def op_search(qstr):
    if not isinstance(qstr, str):
        qstr = ""
    qstr = unicodedata.normalize("NFC", qstr).strip()
    if "\n" in qstr or "\x00" in qstr or len(qstr) > 200:
        raise ApiError(400, "Неверный запрос")
    if len(qstr) < 2:
        return {"q": qstr, "items": [], "total": 0, "truncated": False, "min": 2}
    # MPD "search" is case-insensitive (unlike "find") and matches any tag or file name
    lines = mpd_command("search any " + _mpd_quote(qstr))
    songs, cur = [], None
    for ln in lines:
        k, _, v = ln.partition(": ")
        if k == "file":
            cur = {"path": v}
            songs.append(cur)
        elif cur is not None and k in ("Title", "Artist", "Album") and k.lower() not in cur:
            cur[k.lower()] = v
    items = []
    for sg in songs:
        p = sg["path"]
        if p.startswith(TRASH_NAME + "/") or not is_audio(os.path.basename(p)):
            continue
        base = os.path.splitext(os.path.basename(p))[0]
        items.append({"path": p, "title": sg.get("title") or base, "name": base,
                      "artist": sg.get("artist", ""), "album": sg.get("album", ""),
                      "folder": p.rsplit("/", 1)[0] if "/" in p else ""})
    total = len(items)
    return {"q": qstr, "items": items[:SEARCH_MAX], "total": total, "truncated": total > SEARCH_MAX}


def op_search_play(path):
    """Play a library track now: if it is already in the queue, jump to it;
    otherwise insert it right after the current track and jump there."""
    full, rel = media_path(path)
    if not os.path.isfile(full) or not is_audio(os.path.basename(full)):
        raise ApiError(400, "Это не аудиофайл")
    items = _queue_items()
    st = player_state()
    curpos = st.get("pos") if st.get("state") in ("playing", "paused") else 0
    same = [it["pos"] for it in items if it["path"] == rel]
    if same:
        target = next((p for p in same if curpos and p >= curpos), same[0])
        how = "inplace"
    elif curpos:
        rc, out = mpc("insert", rel)
        if rc != 0:
            raise ApiError(500, "mpc insert: " + out)
        target = curpos + 1
        how = "inserted"
    else:
        mpc_add_many([rel])
        target = len(_queue_items())
        how = "added"
    rc, out = mpc("play", str(target))
    if rc != 0:
        raise ApiError(500, "mpc play: " + out)
    return {"ok": True, "how": how, "pos": target, "player": player_state()}


def op_player_cmd(cmd, body):
    if cmd == "toggle":
        st = player_state()["state"]
        rc, out = mpc("pause") if st == "playing" else mpc("play")
    elif cmd in ("next", "prev", "stop", "pause", "play"):
        rc, out = mpc(cmd)
    elif cmd == "volume":
        if "delta" in body:
            try:
                d = int(body["delta"])
            except Exception:
                raise ApiError(400, "Неверная громкость")
            d = max(-100, min(100, d))
            rc, out = mpc("volume", ("+" if d >= 0 else "") + str(d))
        else:
            try:
                v = int(body.get("value"))
            except Exception:
                raise ApiError(400, "Неверная громкость")
            rc, out = mpc("volume", str(max(0, min(100, v))))
    else:
        raise ApiError(404, "Нет такой команды")
    if rc != 0:
        raise ApiError(500, "mpc: " + out)
    return {"ok": True, "player": player_state()}


def boot_choice():
    try:
        with open(BOOT_FILE, "r", encoding="utf-8") as f:
            v = f.readline().strip()
    except OSError:
        return "auto"
    if not v or v == "auto":
        return "auto"
    try:
        full, name = playlist_file(v)
    except ApiError:
        return "auto"
    return name if os.path.isfile(full) else "auto"


def set_boot_choice(v):
    if v in (None, "", "auto"):
        try:
            os.unlink(BOOT_FILE)
        except FileNotFoundError:
            pass
        return "auto"
    full, name = playlist_file(v)
    if not os.path.isfile(full):
        raise ApiError(404, "Плейлист не найден")
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = BOOT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(name + "\n")
    os.chmod(tmp, 0o640)
    os.replace(tmp, BOOT_FILE)
    return name


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "VikaAudioWeb/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def _send(self, status, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_JSON:
            raise ApiError(413, "Слишком большой запрос")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "Неверный JSON")

    def _check_origin(self):
        # reject cross-site browser requests (CSRF from other pages on the LAN)
        origin = self.headers.get("Origin")
        if origin:
            host = self.headers.get("Host", "")
            if urlsplit(origin).netloc != host:
                raise ApiError(403, "Чужой origin")
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise ApiError(403, "Чужой сайт")

    def _route(self):
        u = urlsplit(self.path)
        q = {k: v[-1] for k, v in parse_qs(u.query, keep_blank_values=True, encoding="utf-8").items()}
        path = u.path
        m = self.command
        if m in ("GET", "HEAD"):
            if path in ("/", "/index.html"):
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if path == "/api/list":
                return self._send(200, op_list(q.get("path", "")))
            if path == "/api/playlists":
                return self._send(200, {"playlists": list_playlists()})
            if path == "/api/playlist":
                tracks = read_playlist(q.get("name", ""))
                out = []
                for t in tracks:
                    p = os.path.join(MEDIA, t)
                    out.append({"path": t, "exists": os.path.isfile(p),
                                "size": os.path.getsize(p) if os.path.isfile(p) else 0})
                return self._send(200, {"name": q.get("name", ""), "tracks": out})
            if path == "/api/trash":
                return self._send(200, op_trash_list())
            if path == "/api/player":
                return self._send(200, player_state())
            if path == "/api/queue":
                return self._send(200, op_queue_list())
            if path == "/api/search":
                return self._send(200, op_search(q.get("q", "")))
            if path == "/api/boot":
                return self._send(200, {"boot": boot_choice(),
                                        "playlists": [p["name"] for p in list_playlists()]})
            if path == "/api/status":
                du = shutil.disk_usage(MEDIA)
                return self._send(200, {"disk": {"free": du.free, "total": du.total}, "update": _upd_last,
                                        "player": player_state(), "boot": boot_choice()})
            raise ApiError(404, "Нет такого пути")
        self._check_origin()
        if m == "PUT" and path == "/api/upload":
            if "Content-Length" not in self.headers:
                raise ApiError(411, "Нужен Content-Length")
            n = int(self.headers["Content-Length"])
            return self._send(200, op_upload(q.get("path", ""), q.get("name", ""), self.rfile, n))
        body = self._json_body() if m in ("POST", "PUT") else {}
        if m == "POST":
            if path == "/api/mkdir":
                return self._send(200, op_mkdir(body.get("path", ""), body.get("name")))
            if path == "/api/rename":
                return self._send(200, op_rename(body.get("path", ""), body.get("name")))
            if path == "/api/move":
                return self._send(200, op_move(body.get("path", ""), body.get("dest", "")))
            if path == "/api/delete":
                return self._send(200, op_delete(body.get("path", "")))
            if path == "/api/trash/restore":
                return self._send(200, op_trash_restore(body.get("id")))
            if path == "/api/trash/empty":
                return self._send(200, op_trash_empty())
            if path == "/api/playlist/create":
                full, name = playlist_file(body.get("name", ""))
                with _lock:
                    if os.path.lexists(full):
                        raise ApiError(409, "Плейлист уже существует")
                    write_playlist(name, body.get("tracks") or [])
                schedule_update()
                return self._send(200, {"ok": True, "name": name})
            if path == "/api/playlist/save":
                tracks = body.get("tracks")
                if not isinstance(tracks, list):
                    raise ApiError(400, "Неверный список")
                full, name = playlist_file(body.get("name", ""))
                if not os.path.isfile(full):
                    raise ApiError(404, "Плейлист не найден")
                with _lock:
                    name, cnt = write_playlist(name, tracks)
                schedule_update()
                return self._send(200, {"ok": True, "count": cnt})
            if path == "/api/playlist/delete":
                return self._send(200, op_playlist_delete(body.get("name", "")))
            if path == "/api/playlist/play":
                return self._send(200, op_playlist_play(body.get("name", ""), body.get("pos")))
            if path == "/api/playlist/append":
                return self._send(200, op_playlist_append(body.get("name", "")))
            if path == "/api/play/file":
                return self._send(200, op_play_file(body.get("path", "")))
            if path == "/api/play/folder":
                return self._send(200, op_play_folder(body.get("path", "")))
            if path == "/api/queue/add":
                return self._send(200, op_enqueue(body.get("path", "")))
            if path == "/api/queue/remove":
                return self._send(200, op_queue_remove(body))
            if path == "/api/queue/play":
                return self._send(200, op_queue_play(body.get("pos")))
            if path == "/api/search/play":
                return self._send(200, op_search_play(body.get("path", "")))
            if path == "/api/track/trash":
                return self._send(200, op_track_trash(body))
            if path == "/api/volume":
                b2 = dict(body); b2.pop("delta", None)
                if "value" not in b2:
                    raise ApiError(400, "Неверная громкость")
                return self._send(200, op_player_cmd("volume", b2))
            if path.startswith("/api/player/"):
                return self._send(200, op_player_cmd(path[len("/api/player/"):], body))
            if path == "/api/boot":
                return self._send(200, {"ok": True, "boot": set_boot_choice(body.get("name"))})
            if path == "/api/update":
                rc, out = mpc("update", timeout=120)
                return self._send(200, {"ok": rc == 0, "out": out})
        raise ApiError(404, "Нет такого пути")

    def _handle(self):
        try:
            self._route()
        except ApiError as e:
            self.close_connection = True
            self._send(e.status, {"error": e.msg})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except OSError as e:
            self.close_connection = True
            if e.errno == errno.EROFS:
                self._send(500, {"error": "Только чтение (USB-флешка?)"})
            else:
                self._send(500, {"error": "Ошибка: " + (e.strerror or str(e))})
        except Exception as e:  # noqa
            self.close_connection = True
            self._send(500, {"error": "Ошибка: " + str(e)})

    do_GET = do_HEAD = do_POST = do_PUT = _handle


PAGE = r"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>Vika Audio — файлы и плейлисты</title>
<style>
:root{
 --bg:#0f1115;--card:#171a20;--card2:#1e222a;--hover:#232833;--line:#2a2f38;--line2:#353b46;
 --fg:#e9ecf1;--mut:#9aa3ae;--acc:#4c8bf5;--acc2:#3a74d8;--accbg:#1d2b45;
 --bad:#e5636a;--badbg:#3a1f23;--badline:#6b2f35;--ok:#3fb96a;--dir:#f2c45a;
 --r:12px;--rs:9px;--gap:12px;--tap:44px;--ph:96px;
 --font:system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans","Helvetica Neue",Arial,sans-serif;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.45 var(--font);padding-bottom:calc(var(--ph) + 16px);overflow-x:hidden;-webkit-tap-highlight-color:transparent}
[hidden]{display:none!important}
.muted{color:var(--mut)}
/* ---------- header */
header{position:sticky;top:0;z-index:5;display:flex;flex-wrap:wrap;align-items:center;gap:10px 16px;padding:10px max(16px,env(safe-area-inset-right)) 10px max(16px,env(safe-area-inset-left));background:rgba(23,26,32,.96);border-bottom:1px solid var(--line);backdrop-filter:blur(8px)}
header h1{font-size:19px;font-weight:650;margin:0;white-space:nowrap;letter-spacing:.2px}
.tabs{display:flex;gap:4px;padding:4px;background:var(--bg);border:1px solid var(--line);border-radius:var(--r)}
.tab{min-height:40px;padding:0 18px;border-radius:var(--rs);border:0;background:transparent;color:var(--mut);font-size:15.5px;font-weight:550;cursor:pointer}
.tab:hover{color:var(--fg);background:var(--hover);border:0}
.tab.on{background:var(--acc);color:#fff}
#disk{margin-left:auto;color:var(--mut);font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
/* ---------- layout */
main{width:100%;max-width:1440px;margin:0 auto;padding:16px max(16px,env(safe-area-inset-right)) 16px max(16px,env(safe-area-inset-left))}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:var(--gap)}
.toolbar{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:8px}
/* ---------- buttons */
button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;min-height:var(--tap);padding:0 14px;border-radius:var(--rs);border:1px solid var(--line2);background:var(--card2);color:var(--fg);cursor:pointer;font:inherit;font-size:15px;line-height:1.2;white-space:nowrap;user-select:none;transition:background .12s,border-color .12s}
button:hover{border-color:var(--acc);background:var(--hover)}
button:active{transform:translateY(1px)}
button:focus-visible,.tab:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff}
button.pri:hover{background:var(--acc2)}
button.bad{background:var(--badbg);border-color:var(--badline);color:#ffd9db}
button.bad:hover{border-color:var(--bad)}
button.sm{min-width:40px;min-height:40px;padding:0 9px;font-size:16px}
button.go{color:#9fc1ff}
button.del:hover{border-color:var(--bad);background:var(--badbg)}
button:disabled{opacity:.4;cursor:default;transform:none}
button:disabled:hover{border-color:var(--line2);background:var(--card2)}
button.pri:disabled:hover{background:var(--acc);border-color:var(--acc)}
input[type=checkbox]{width:22px;height:22px;margin:0;accent-color:var(--acc);cursor:pointer}
input[type=search]{-webkit-appearance:none;appearance:none}input[type=search],input[type=text],input:not([type]),select{font:inherit;color:var(--fg);background:var(--card2);border:1px solid var(--line2);border-radius:var(--rs)}
/* ---------- breadcrumbs */
.crumb{display:flex;flex-wrap:wrap;align-items:center;gap:2px;font-size:16px;min-width:0}
.crumb a{color:#9fc1ff;cursor:pointer;text-decoration:none;padding:6px 8px;border-radius:8px;overflow-wrap:anywhere}
.crumb a:hover{background:var(--hover)}
.crumb a:last-child{color:var(--fg);font-weight:600}
.crumb span{color:var(--mut)}
/* ---------- upload */
#drop{border:2px dashed var(--line2);border-radius:var(--r);padding:12px;text-align:center;color:var(--mut);margin-bottom:var(--gap);font-size:14.5px}
#drop.hi{border-color:var(--acc);color:var(--fg);background:var(--accbg)}
@media (hover:none){#drop{display:none}}
#ups{font-size:14px}
#ups>div{background:var(--card);border:1px solid var(--line);border-radius:var(--rs);padding:8px 12px;margin-bottom:6px;overflow-wrap:anywhere}
.prog{height:6px;background:#2c313a;border-radius:3px;overflow:hidden;margin-top:6px}.prog>i{display:block;height:100%;background:var(--ok);width:0;transition:width .2s}
/* ---------- lists (tables rendered as rows) */
table.list{display:block;width:100%;border-collapse:separate;background:var(--card);border:1px solid var(--line);border-radius:var(--r);overflow:hidden}
table.list thead,table.list tbody{display:block}
table.list tr{display:grid;align-items:center;column-gap:12px;row-gap:6px;min-height:52px;padding:6px 12px;border-bottom:1px solid var(--line)}
table.list tbody tr:last-child{border-bottom:0}
table.list tbody tr:hover{background:var(--hover)}
table.list td,table.list th{display:block;padding:0;border:0;min-width:0;text-align:left}
table.list th{color:var(--mut);font-weight:550;font-size:13.5px;text-transform:uppercase;letter-spacing:.4px}
table.list thead tr{min-height:46px;background:var(--card2)}
table.list thead tr:hover{background:var(--card2)}
table.list td:only-child{grid-column:1/-1}
td.nm{overflow-wrap:anywhere;cursor:pointer;padding:6px 0!important;line-height:1.35}
td.sz{white-space:nowrap;color:var(--mut);text-align:right!important;font-size:14px;font-variant-numeric:tabular-nums}
th.sz{text-align:right!important}
td.ac{display:flex!important;flex-wrap:wrap;gap:6px;justify-content:flex-end}
td.ac:empty,.ftab td:nth-child(4):empty{display:none!important}
.dir{color:var(--dir);font-weight:550}
.miss{color:var(--bad);text-decoration:line-through}
tr.drag{opacity:.4}
table.ptab tr[draggable]{cursor:grab}
/* files: [cb] [name] [size] [actions] */
.ftab tr{grid-template-columns:28px minmax(0,1fr) auto auto}
/* playlist tracks: [#] [name] [actions] */
.ptab tr{grid-template-columns:34px minmax(0,1fr) auto}
.ptab td:first-child{text-align:right!important;font-variant-numeric:tabular-nums}
/* trash: [name] [date] [size] [action] */
.ttab tr{grid-template-columns:minmax(0,1fr) auto auto auto}
.ttab td:nth-child(2){font-size:14px;white-space:nowrap}
@media (max-width:760px){
 .ftab tr{grid-template-columns:28px minmax(0,1fr) auto}
 .ftab td.ac{grid-column:2/-1;justify-content:flex-start;padding-bottom:4px}
 .ftab thead th:nth-child(4){display:none}
 .ptab td.ac{grid-column:2/-1;justify-content:flex-start;padding-bottom:4px}
 .ttab tr{grid-template-columns:minmax(0,1fr) auto auto}
 .ttab td:first-child{grid-column:1/-1;padding-top:6px}
 .ttab td:nth-child(2){justify-self:start}
}
/* ---------- playlists */
.boot{display:flex;gap:8px 12px;align-items:center;flex-wrap:wrap;margin-bottom:var(--gap);background:var(--card);border:1px solid var(--line);padding:10px 14px;border-radius:var(--r)}
.boot label{font-weight:600}
.boot select{min-height:var(--tap);padding:0 10px;font-size:16px;max-width:100%;min-width:0;flex:0 1 360px}
#bootHint{font-size:14px;flex:1 1 220px}
.cols{display:grid;grid-template-columns:300px minmax(0,1fr);gap:16px;align-items:start}
@media (max-width:860px){.cols{grid-template-columns:minmax(0,1fr)}}
#pls{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:6px;display:flex;flex-direction:column;gap:2px;max-height:60vh;overflow:auto}
#pls p{margin:10px}
.pl{display:flex;align-items:center;gap:10px;min-height:48px;padding:8px 12px;border-radius:var(--rs);cursor:pointer;border:1px solid transparent}
.pl:hover{background:var(--hover)}
.pl.on{background:var(--accbg);border-color:var(--acc)}
.pl .pln{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.badge{flex:none;min-width:28px;padding:1px 8px;border-radius:999px;background:var(--line);color:var(--mut);font-size:13px;text-align:center;font-variant-numeric:tabular-nums}
.pl.on .badge{background:var(--acc);color:#fff}
#pled>p{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:16px;margin:0}
.plhead{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;margin-bottom:var(--gap)}
.plttl{display:flex;align-items:baseline;gap:10px;min-width:0;flex:1 1 240px}
.plttl b{font-size:19px;overflow-wrap:anywhere}
.plhead .bar{margin:0}
/* ---------- player */
#player{position:fixed;left:0;right:0;bottom:0;z-index:10;display:grid;grid-template-columns:minmax(0,1fr) auto minmax(320px,460px);grid-template-areas:"t c v";align-items:center;gap:10px 24px;padding:10px max(16px,env(safe-area-inset-right)) max(10px,env(safe-area-inset-bottom)) max(16px,env(safe-area-inset-left));background:rgba(20,23,29,.97);border-top:1px solid var(--line2);box-shadow:0 -8px 24px rgba(0,0,0,.35);backdrop-filter:blur(8px)}
#player .pt{grid-area:t;min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;font-weight:600;font-size:16px}
#player .pt small{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--mut);font-weight:400;font-size:13.5px;margin-top:2px;font-variant-numeric:tabular-nums}
#player .pctl{grid-area:c;display:flex;align-items:center;gap:8px}
#player .pvol{grid-area:v;display:flex;align-items:center;gap:8px;min-width:0}
#player button{min-width:48px;min-height:48px;padding:0 10px;font-size:20px;border-radius:12px}
#player #pToggle{min-width:60px;min-height:52px;background:var(--acc);border-color:var(--acc);color:#fff;font-size:22px;border-radius:999px}
#player #pToggle:hover{background:var(--acc2)}
#player .pvol button{font-size:22px;font-weight:700}
#player .vol{flex:none;min-width:4.2ch;text-align:center;font-size:18px;font-weight:700;color:var(--fg);font-variant-numeric:tabular-nums}
#player .vol:empty::before{content:"—";color:var(--mut)}
#player .vico{flex:none;font-size:20px;line-height:1}
#pVolSlider{--v:50%;flex:1 1 auto;width:100%;min-width:90px;height:44px;margin:0;background:transparent;cursor:pointer;touch-action:none;-webkit-appearance:none;appearance:none;accent-color:var(--acc)}
#pVolSlider::-webkit-slider-runnable-track{height:12px;border-radius:6px;background:linear-gradient(to right,var(--acc) 0 var(--v),#3a404a var(--v) 100%)}
#pVolSlider::-webkit-slider-thumb{-webkit-appearance:none;appearance:none;width:30px;height:30px;border-radius:50%;background:#fff;margin-top:-9px;border:4px solid var(--acc);box-shadow:0 1px 4px rgba(0,0,0,.5)}
#pVolSlider::-moz-range-track{height:12px;border-radius:6px;background:#3a404a}
#pVolSlider::-moz-range-progress{height:12px;border-radius:6px;background:var(--acc)}
#pVolSlider::-moz-range-thumb{width:24px;height:24px;border-radius:50%;background:#fff;border:4px solid var(--acc);box-shadow:0 1px 4px rgba(0,0,0,.5)}
@media (max-width:900px){
 #player{grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"t c" "v v";gap:8px 12px;padding-top:8px}
}
@media (max-width:480px){
 #player .pctl{gap:4px}
 #player button{min-width:44px;min-height:44px;padding:0 6px;font-size:18px}
 #player #pToggle{min-width:50px;min-height:46px}
 #player .vico{display:none}
 #player .pt{font-size:15px}
 header h1{font-size:17px}
}
/* ---------- player actions: add to playlist / remove from queue / queue */
#player{grid-template-columns:minmax(0,1fr) auto auto minmax(240px,400px);grid-template-areas:"t c a v"}
#player .pact{grid-area:a;display:flex;align-items:center;gap:8px}
#player .pact .lbl{font-size:15px;font-weight:600}
#player #pMore{display:none}
#player .pact button:disabled{opacity:.4;cursor:default}
@media (max-width:1500px){#player .pact .lbl{display:none}#player{grid-template-columns:minmax(0,1fr) auto auto minmax(220px,360px)}}
@media (max-width:900px){
 #player{grid-template-columns:minmax(0,1fr) auto auto;grid-template-areas:"t c a" "v v v"}
 #player .pact{gap:4px}
}
@media (max-width:640px){
 #player .pact #pAddPl,#player .pact #pUnq,#player .pact #pQueue{display:none}
 #player #pMore{display:inline-flex;align-items:center;justify-content:center}
}
.pmenu{position:fixed;right:10px;bottom:calc(var(--ph) + 8px);z-index:30;background:var(--card);border:1px solid var(--line2);border-radius:14px;padding:8px;display:flex;flex-direction:column;gap:6px;min-width:250px;box-shadow:0 12px 36px rgba(0,0,0,.55)}
.pmenu[hidden],.qpanel[hidden]{display:none}
.pmenu .pmh{color:var(--mut);font-size:13.5px;padding:4px 8px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:80vw}
.pmenu button{justify-content:flex-start;text-align:left;min-height:46px;font-size:16px;padding:0 12px}
.qpanel{position:fixed;right:12px;bottom:calc(var(--ph) + 8px);z-index:29;width:min(560px,calc(100vw - 24px));max-height:min(70vh,640px);display:flex;flex-direction:column;background:var(--card);border:1px solid var(--line2);border-radius:14px;box-shadow:0 12px 36px rgba(0,0,0,.55);overflow:hidden}
.qhead{display:flex;align-items:center;gap:10px;padding:8px 10px 8px 14px;border-bottom:1px solid var(--line);font-size:16px}
.qhead .muted{flex:1;white-space:nowrap}
.qhead button{min-width:40px;min-height:40px}
.qlist{overflow:auto;padding:4px 6px}
.qrow{display:grid;grid-template-columns:3.2em minmax(0,1fr) auto auto auto auto;align-items:center;gap:6px;padding:3px 4px;border-radius:10px;min-height:48px}
.qrow.cur{background:rgba(59,130,246,.18)}
.qrow .qn{color:var(--mut);text-align:right;font-variant-numeric:tabular-nums}
.qrow.cur .qn{color:var(--acc);font-weight:700}
.qrow .qt{overflow-wrap:anywhere;cursor:pointer;padding:6px 2px}
.qrow button{min-width:42px;min-height:42px;padding:0 8px}
#player .pt{cursor:pointer;border-radius:10px;padding:2px 6px;margin-left:-6px;-webkit-tap-highlight-color:transparent}
#player .pt:hover{background:rgba(255,255,255,.05)}
#player .pt.open{background:rgba(59,130,246,.16)}
.qpanel{transform:translateY(16px);opacity:0;transition:transform .22s ease,opacity .22s ease;visibility:hidden}
.qpanel.show{transform:none;opacity:1;visibility:visible}
.qsw{display:flex;background:var(--card2);border:1px solid var(--line2);border-radius:12px;padding:3px;gap:3px}
.qsw button{min-height:40px;padding:0 12px;font-size:15px;border:0;background:transparent;border-radius:9px;white-space:nowrap}
.qsw button.on{background:var(--acc);color:#fff}
.qcrumbs{display:flex;flex-wrap:wrap;align-items:center;gap:4px;padding:6px 14px;border-bottom:1px solid var(--line);font-size:14.5px;color:var(--mut)}
.qcrumbs:empty{display:none}
.qcrumbs button{min-height:34px;padding:0 8px;font-size:14.5px;background:transparent;border:0;color:var(--acc)}
.qrow.f{grid-template-columns:minmax(0,1fr) auto auto auto auto auto}
.qrow .fsz{color:var(--mut);font-size:13px;white-space:nowrap}
/* play button right on a playlist row (main list and bottom panel) */
.pl .plplay,.qrow .plplay{flex:none;color:#9fc1ff}
.pl .plplay{min-width:44px;min-height:44px}
.qrow.p{grid-template-columns:minmax(0,1fr) auto auto auto}
.qrow .qt.plopen{color:var(--fg)}
/* delete from device (to trash) */
.qrow button.trash{color:#ffb3b7}
.qrow button.trash:hover{border-color:var(--bad);background:var(--badbg)}
.qrow.qm{grid-template-columns:3.2em minmax(0,1fr) auto auto}
.qrow.f.qm{grid-template-columns:minmax(0,1fr) auto auto auto auto}
.rowmenu{position:fixed;z-index:40;background:var(--card);border:1px solid var(--line2);border-radius:14px;padding:8px;display:flex;flex-direction:column;gap:6px;min-width:260px;max-width:calc(100vw - 16px);box-shadow:0 12px 36px rgba(0,0,0,.55)}
.rowmenu .pmh{color:var(--mut);font-size:13.5px;padding:4px 8px;overflow-wrap:anywhere}
.rowmenu button{justify-content:flex-start;text-align:left;min-height:46px;font-size:16px;padding:0 12px}
.pltools{display:flex;flex-wrap:wrap;gap:8px;padding:6px 4px 8px;border-bottom:1px solid var(--line);margin-bottom:4px}
.pltools button{flex:1 1 auto;min-height:42px}
.searchbar{gap:8px;margin-bottom:10px}
.searchbar input{flex:1 1 auto;min-width:0;min-height:46px;padding:8px 14px;font-size:16px;border-radius:var(--r)}
.qrow.s{grid-template-columns:minmax(0,1fr) auto auto auto auto}
.searchbar input::-webkit-search-cancel-button,.psearch input::-webkit-search-cancel-button{-webkit-appearance:none;appearance:none}
.qrow .sinfo{min-width:0;cursor:pointer;padding:4px 2px}
.qrow .sinfo .st{overflow-wrap:anywhere}
.qrow .sinfo .ss{color:var(--mut);font-size:13px;overflow-wrap:anywhere}
.shead{color:var(--mut);font-size:14px;padding:4px 6px 6px}
.psearch{display:flex;gap:6px;padding:8px 10px;border-bottom:1px solid var(--line)}
.psearch input{flex:1 1 auto;min-width:0;min-height:42px;padding:6px 12px;font-size:16px}
.plnarrow{display:none}
@media (max-width:860px){.plwide{display:none}.plnarrow{display:inline}}
/* player title: readable on phones (full-width row, up to 2 lines) */
#player .pt .ptt{display:block;min-width:0;overflow:hidden;text-overflow:ellipsis}
@media (max-width:640px){
 #player{grid-template-areas:"t t t" "c c a" "v v v"!important;grid-template-columns:minmax(0,1fr) auto auto!important}
 #player .pt{white-space:normal}
 #player .pt .ptt{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere;white-space:normal;line-height:1.25}
}
@media (max-width:640px){.qpanel{right:6px;width:calc(100vw - 12px)}.qsw button{padding:0 9px;font-size:14.5px}.qhead{gap:6px;padding-left:8px;padding-right:6px}.qrow.f{grid-template-columns:minmax(0,1fr) auto auto auto auto}.qrow .fsz{display:none}}
@media (max-width:480px){#qcount{display:none}}
@media (max-width:420px){.qsw button{padding:0 6px;font-size:13.5px}.qhead .muted{flex:0 1 auto;font-size:13px;white-space:nowrap}}
/* ---------- narrow header */
@media (max-width:640px){
 header{padding-top:8px;padding-bottom:8px}
 .tabs{order:3;flex:1 1 100%}
 .tab{flex:1 1 0;padding:0 6px}
 main{padding-top:12px}
 .bar>button{flex:1 1 auto}
}
@media (max-width:420px){.tab{font-size:14px;padding:0 4px}header h1{font-size:16px}}
/* ---------- toast & dialog */
#toast{position:fixed;bottom:calc(var(--ph) + 14px);left:50%;transform:translateX(-50%);background:#2b3039;border:1px solid var(--line2);color:var(--fg);padding:12px 18px;border-radius:var(--r);display:none;z-index:20;max-width:min(92vw,640px);box-shadow:0 8px 24px rgba(0,0,0,.45);overflow-wrap:anywhere}
#toast.err{background:#5a2328;border-color:var(--badline)}
dialog{background:var(--card);color:var(--fg);border:1px solid var(--line2);border-radius:16px;padding:20px;width:min(560px,92vw);max-width:92vw;box-shadow:0 20px 60px rgba(0,0,0,.6)}
dialog::backdrop{background:rgba(5,7,10,.65)}
dialog #dlgt{margin:0 0 12px;font-size:17px;font-weight:600}
dialog input{width:100%;min-height:var(--tap);padding:8px 12px!important;font-size:17px}
dialog select{width:100%;font-size:16px;padding:6px;background:var(--card2);color:var(--fg);border:1px solid var(--line2);border-radius:var(--rs)}
dialog select option{padding:8px 6px}
dialog .bar{margin:16px 0 0}
dialog .bar button{min-width:110px}
</style></head><body>
<header><h1>🎵 Vika Audio</h1>
<nav class="tabs"><button class="tab on" data-t="files">📂 Файлы</button><button class="tab" data-t="pl">📃 Плейлисты</button><button class="tab" data-t="trash">🗑 Корзина</button></nav>
<span id="disk"></span></header>
<main>
<section id="files">
 <div class="bar searchbar"><input type="search" id="fileSearch" placeholder="🔍 Поиск: имя, исполнитель, альбом" autocomplete="off" enterkeyhint="search" aria-label="Поиск"><button id="fileSearchClear" title="Очистить поиск" aria-label="Очистить поиск" hidden>✖</button></div>
 <div id="searchRes" hidden></div>
 <div id="filesBody">
 <div class="bar"><div class="crumb" id="crumb"></div></div>
 <div class="bar toolbar">
  <button class="pri" id="bUp">⬆ Загрузить файлы</button><input type="file" id="fin" multiple hidden>
  <button id="bMk">📁 Новая папка</button>
  <button id="bAddSel" disabled>➕ В плейлист…</button>
  <button id="bMoveSel" disabled>➡ Переместить…</button>
  <button class="bad" id="bDelSel" disabled>🗑 Удалить</button>
  <button id="bRef" title="Обновить список">⟳ Обновить</button>
 </div>
 <div id="drop">Перетащите файлы сюда для загрузки в текущую папку</div>
 <div id="ups"></div>
 <table class="list ftab"><thead><tr><th><input type="checkbox" id="all" title="Выбрать все файлы" aria-label="Выбрать все файлы"></th><th>Имя</th><th class="sz">Размер</th><th></th></tr></thead><tbody id="fl"></tbody></table>
 </div>
</section>
<section id="pl" hidden>
 <div class="boot"><label for="bootSel">🚀 Играть при запуске:</label><select id="bootSel"></select><span class="muted" id="bootHint">Флешка, если вставлена, всегда важнее.</span></div>
 <div class="cols"><div>
  <div class="bar"><button class="pri" id="bNewPl">＋ Новый плейлист</button></div>
  <div id="pls"></div></div>
 <div id="pled"><p class="muted">Выберите плейлист<span class="plwide"> слева</span><span class="plnarrow"> выше</span> или создайте новый. Треки добавляются из вкладки «Файлы».</p></div></div>
</section>
<section id="trash" hidden>
 <div class="bar toolbar"><button class="bad" id="bEmpty">🧹 Очистить корзину</button><span class="muted">Удалённое хранится здесь, пока корзину не очистят.</span></div>
 <table class="list ttab"><tbody id="tl"></tbody></table>
</section>
</main>
<div id="player">
 <div class="pt" id="ptitle" role="button" tabindex="0" title="Показать папку текущего трека и очередь">⏹ Ничего не играет</div>
 <div class="pctl"><button id="pPrev" title="Предыдущий" aria-label="Предыдущий">⏮</button><button id="pToggle" title="Играть/пауза" aria-label="Играть/пауза">▶</button><button id="pNext" title="Следующий" aria-label="Следующий">⏭</button><button id="pStop" title="Стоп" aria-label="Стоп">⏹</button></div>
 <div class="pact"><button id="pAddPl" title="Добавить текущий трек в плейлист" aria-label="Добавить текущий трек в плейлист">➕<span class="lbl"> в плейлист</span></button><button id="pUnq" title="Убрать текущий трек из очереди" aria-label="Убрать текущий трек из очереди">🗑</button><button id="pQueue" title="Очередь" aria-label="Очередь">📜</button><button id="pMore" title="Действия с треком" aria-label="Действия с треком" aria-haspopup="true">⋯</button></div>
 <div class="pvol"><span class="vico" aria-hidden="true">🔉</span><button id="pVolDn" title="Тише" aria-label="Тише">−</button><input type="range" id="pVolSlider" min="0" max="100" step="1" value="100" aria-label="Громкость" title="Громкость"><button id="pVolUp" title="Громче" aria-label="Громче">+</button><span class="vol" id="pVol"></span></div>
</div>
<div id="toast"></div>
<div id="pmoreMenu" class="pmenu" hidden><div class="pmh" id="pmoreTitle"></div><button id="pmAddPl">➕ Добавить в плейлист…</button><button id="pmUnq">🗑 Убрать из очереди</button><button id="pmQueue">📜 Очередь</button><button id="pmNewPl">＋ Новый плейлист</button><button id="pmTrash" class="bad">🗑 Удалить с устройства (в корзину)</button></div>
<div id="qpanel" class="qpanel" hidden><div class="qhead"><div class="qsw" role="tablist"><button id="qTabFolder" role="tab">📁 Папка</button><button id="qTabQueue" role="tab">📜 Очередь</button><button id="qTabPls" role="tab">📃 Плейлисты</button><button id="qTabSearch" role="tab" title="Поиск" aria-label="Поиск">🔍</button></div><span class="muted" id="qcount"></span><button id="qClose" title="Закрыть" aria-label="Закрыть">✖</button></div><div class="qcrumbs" id="qcrumbs"></div><div class="qlist" id="qlist"></div></div>
<dialog id="dlg"><form method="dialog"><p id="dlgt"></p><div id="dlgb"></div><div class="bar" style="justify-content:flex-end;margin-top:12px"><button value="cancel">Отмена</button><button value="ok" class="pri" id="dlgok">OK</button></div></form></dialog>
<script>
const $=s=>document.querySelector(s), E=(t,a={},...c)=>{const e=document.createElement(t);for(const k in a){if(k.startsWith('on'))e[k]=a[k];else if(k==='cls')e.className=a[k];else e.setAttribute(k,a[k])}for(const x of c)e.append(x);return e};
let cur='', listing=null, sel=new Set(), curPl=null, plTracks=[], plDirty=false;
function toast(m,err){const t=$('#toast');t.textContent=m;t.className=err?'err':'';t.style.display='block';clearTimeout(t._h);t._h=setTimeout(()=>t.style.display='none',err?5000:2500)}
function fmt(n){if(n==null)return'';const u=['Б','КБ','МБ','ГБ'];let i=0;while(n>=1024&&i<3){n/=1024;i++}return (i?n.toFixed(n<10?1:0):n)+' '+u[i]}
async function api(url,opt={}){const r=await fetch(url,opt);let j={};try{j=await r.json()}catch(e){}if(!r.ok)throw new Error(j.error||('HTTP '+r.status));return j}
const post=(u,b)=>api(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});
const join=(a,b)=>a?a+'/'+b:b;
function disk(d){if(d)$('#disk').textContent='Свободно '+fmt(d.free)+' из '+fmt(d.total)}
// ---------- files
async function load(p){try{listing=await api('/api/list?path='+encodeURIComponent(p));cur=listing.path;sel.clear();renderFiles();disk(listing.disk)}catch(e){toast(e.message,1)}}
function roNow(){return !!(listing&&listing.ro)}
function renderFiles(){const c=$('#crumb');c.textContent='';c.append(E('a',{onclick:()=>load('')},'🏠 Медиатека'));let acc='';for(const s of (cur?cur.split('/'):[])){acc=join(acc,s);const a=acc;c.append(E('span',{},' / '),E('a',{onclick:()=>load(a)},s))}
 const tb=$('#fl');tb.textContent='';
 if(cur){const up=cur.includes('/')?cur.slice(0,cur.lastIndexOf('/')):'';tb.append(E('tr',{},E('td'),E('td',{cls:'nm',onclick:()=>load(up)},'⬆ ..'),E('td'),E('td')))}
 const ro=roNow();
 for(const d of listing.dirs){const p=join(cur,d.name);const dro=ro||d.ro;tb.append(E('tr',{},E('td'),E('td',{cls:'nm dir',onclick:()=>load(p)},'📁 '+d.name+(d.ro?' 🔒':'')),E('td',{cls:'sz'},d.count+' шт.'),
  E('td',{cls:'ac'},E('button',{cls:'sm go',title:'Играть папку',onclick:()=>playFolder(p)},'▶'),' ',...(dro?[]:[E('button',{cls:'sm',title:'Переименовать',onclick:()=>rename(p,d.name)},'✏️'),' ',E('button',{cls:'sm',title:'Переместить',onclick:()=>moveItems([p])},'➡'),' ',E('button',{cls:'sm del',title:'Удалить',onclick:()=>delItems([p])},'🗑')]))))}
 for(const f of listing.files){const p=join(cur,f.name);const cb=E('input',{type:'checkbox'});cb.checked=sel.has(p);cb.onchange=()=>{cb.checked?sel.add(p):sel.delete(p);updSel()};
  tb.append(E('tr',{},E('td',{},cb),E('td',{cls:'nm',onclick:()=>{cb.checked=!cb.checked;cb.onchange()}},'🎵 '+f.name),E('td',{cls:'sz'},fmt(f.size)),
  E('td',{cls:'ac'},...(f.audio?[E('button',{cls:'sm go',title:'Играть',onclick:()=>playFile(p)},'▶'),' ',E('button',{cls:'sm',title:'В очередь',onclick:()=>enqueue(p)},'⊕'),' ']:[]),E('button',{cls:'sm',title:'В плейлист',onclick:()=>addToPl([p])},'➕'),... (ro?[]:[' ',E('button',{cls:'sm',title:'Переименовать',onclick:()=>rename(p,f.name)},'✏️'),' ',E('button',{cls:'sm',title:'Переместить',onclick:()=>moveItems([p])},'➡'),' ',E('button',{cls:'sm del',title:'Удалить',onclick:()=>delItems([p])},'🗑')]))))}
 const old=$('#roHint');if(old)old.remove();
 if(ro){const b=document.createElement('div');b.className='muted';b.id='roHint';b.style.padding='6px 8px';b.textContent='🔒 Папка только для чтения — запись, переименование и удаление недоступны';
  const body=$('#filesBody');if(body)body.insertBefore(b,body.firstChild)}
 if(!listing.dirs.length&&!listing.files.length)tb.append(E('tr',{},E('td'),E('td',{cls:'muted'},'Пусто'),E('td'),E('td')));
 $('#all').checked=false;updSel();$('#bMk').disabled=ro;$('#bUp').disabled=ro}
function updSel(){const n=sel.size;for(const b of ['#bAddSel','#bMoveSel','#bDelSel'])$(b).disabled=!n;if(n){$('#bAddSel').textContent='➕ В плейлист… ('+n+')'}else $('#bAddSel').textContent='➕ В плейлист…'}
$('#all').onchange=e=>{sel.clear();if(e.target.checked)for(const f of listing.files)sel.add(join(cur,f.name));renderFiles();if(e.target.checked)$('#all').checked=true};
$('#bRef').onclick=()=>load(cur);
function ask(title,build){return new Promise(res=>{const d=$('#dlg');$('#dlgt').textContent=title;const b=$('#dlgb');b.textContent='';const v=build(b);d.onclose=()=>res(d.returnValue==='ok'?v():null);d.showModal()})}
async function askText(title,val){let inp;const r=await ask(title,b=>{inp=E('input',{style:'width:100%;font-size:17px;padding:8px'});inp.value=val||'';b.append(inp);setTimeout(()=>{inp.focus();inp.select()},50);inp.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();$('#dlg').close('ok')}};return()=>inp.value.trim()});return r}
async function pickFolder(title,exclude){let s;const all=await allDirs();const r=await ask(title,b=>{s=E('select',{size:Math.min(12,all.length)});for(const d of all){if(exclude&&(d===exclude||d.startsWith(exclude+'/')))continue;s.append(E('option',{value:d},d===''?'🏠 Медиатека (корень)':d))}b.append(s);return()=>s.value});return r}
async function allDirs(){const out=[''];async function walk(p){const l=await api('/api/list?path='+encodeURIComponent(p));for(const d of l.dirs){const q=join(p,d.name);out.push(q);await walk(q)}}await walk('');return out}
async function rename(p,old){const n=await askText('Новое имя:',old);if(!n||n===old)return;try{const r=await post('/api/rename',{path:p,name:n});toast('Переименовано'+(r.playlists&&r.playlists.length?' (обновлены плейлисты: '+r.playlists.join(', ')+')':''));load(cur)}catch(e){toast(e.message,1)}}
async function moveItems(ps){const d=await pickFolder('Переместить в папку:',ps.length===1?ps[0]:null);if(d==null)return;let ok=0;for(const p of ps){try{await post('/api/move',{path:p,dest:d});ok++}catch(e){toast(p.split('/').pop()+': '+e.message,1)}}if(ok)toast('Перемещено: '+ok);load(cur)}
async function delItems(ps){if(!confirm('Удалить в корзину ('+ps.length+')?\n'+ps.map(p=>p.split('/').pop()).join('\n')))return;let ok=0;for(const p of ps){try{await post('/api/delete',{path:p});ok++}catch(e){toast(e.message,1)}}if(ok)toast('В корзине: '+ok);load(cur)}
$('#bMk').onclick=async()=>{const n=await askText('Имя новой папки:','');if(!n)return;try{await post('/api/mkdir',{path:cur,name:n});load(cur)}catch(e){toast(e.message,1)}};
$('#bDelSel').onclick=()=>delItems([...sel]);$('#bMoveSel').onclick=()=>moveItems([...sel]);$('#bAddSel').onclick=()=>addToPl([...sel]);
// upload: one PUT per file, browser streams the File from disk
$('#bUp').onclick=()=>$('#fin').click();$('#fin').onchange=e=>{uploadFiles([...e.target.files]);e.target.value=''};
const drop=$('#drop');['dragenter','dragover'].forEach(t=>drop.addEventListener(t,e=>{e.preventDefault();drop.classList.add('hi')}));['dragleave','drop'].forEach(t=>drop.addEventListener(t,e=>{e.preventDefault();drop.classList.remove('hi')}));
drop.addEventListener('drop',e=>uploadFiles([...e.dataTransfer.files]));
async function uploadFiles(files){if(!files.length)return;const dir=cur,box=$('#ups');let ok=0;for(const f of files){const row=E('div',{},f.name+' — 0%');const bar=E('div',{cls:'prog'},E('i'));row.append(bar);box.append(row);
 try{await new Promise((res,rej)=>{const x=new XMLHttpRequest();x.open('PUT','/api/upload?path='+encodeURIComponent(dir)+'&name='+encodeURIComponent(f.name));x.upload.onprogress=ev=>{if(ev.lengthComputable){const pc=Math.round(ev.loaded*100/ev.total);bar.firstChild.style.width=pc+'%';row.firstChild.textContent=f.name+' — '+pc+'%'}};
  x.onload=()=>{if(x.status<300)res();else{let m='HTTP '+x.status;try{m=JSON.parse(x.responseText).error}catch(e){}rej(new Error(m))}};x.onerror=()=>rej(new Error('сеть'));x.send(f)});
  row.firstChild.textContent=f.name+' — ✓';ok++;setTimeout(()=>row.remove(),3000)}catch(e){row.firstChild.textContent=f.name+' — ✗ '+e.message;row.style.color='#e05555'}}
 if(ok)toast('Загружено: '+ok);if(cur===dir)load(cur)}
// ---------- playlists
async function loadPls(){try{const r=await api('/api/playlists');const b=$('#pls');b.textContent='';for(const p of r.playlists){b.append(E('div',{cls:'pl'+(p.name===curPl?' on':''),title:p.name,onclick:()=>openPl(p.name)},E('span',{cls:'pln'},'📃 '+p.name),E('span',{cls:'badge'},String(p.count)),E('button',{cls:'sm go plplay',title:'Играть плейлист «'+p.name+'»','aria-label':'Играть плейлист «'+p.name+'»',onclick:e=>{e.stopPropagation();playPlaylistByName(p.name)}},'▶')))}if(!r.playlists.length)b.append(E('p',{cls:'muted'},'Плейлистов нет'))}catch(e){toast(e.message,1)}}
async function openPl(n,force){if(plDirty&&!force&&!confirm('Есть несохранённые изменения. Открыть другой плейлист?'))return;try{const r=await api('/api/playlist?name='+encodeURIComponent(n));curPl=n;plTracks=r.tracks;plDirty=false;loadPls();renderPl()}catch(e){toast(e.message,1)}}
function renderPl(){const b=$('#pled');b.textContent='';if(curPl==null)return;b.append(E('div',{cls:'plhead'},E('div',{cls:'plttl'},E('b',{},'📃 '+curPl+(plDirty?' *':'')),E('span',{cls:'muted'},plTracks.length+' треков')),E('div',{cls:'bar'},
 E('button',{cls:'pri',onclick:savePl},'💾 Сохранить'),E('button',{onclick:playPl},'▶ Играть'),E('button',{onclick:()=>{switchTab('files');toast('Отметьте файлы и нажмите «В плейлист…»')}},'➕ Добавить треки'),E('button',{cls:'bad',onclick:delPl},'🗑 Удалить плейлист'))));
 const tb=E('tbody');plTracks.forEach((t,i)=>{const tr=E('tr',{draggable:'true'});tr.ondragstart=e=>{e.dataTransfer.setData('text/plain',i);tr.classList.add('drag')};tr.ondragend=()=>tr.classList.remove('drag');
  tr.ondragover=e=>e.preventDefault();tr.ondrop=e=>{e.preventDefault();const f=+e.dataTransfer.getData('text/plain');if(f===i)return;const [x]=plTracks.splice(f,1);let j=plTracks.indexOf(t);if(f<i)j+=1;plTracks.splice(j,0,x);plDirty=true;renderPl()};
  tr.append(E('td',{cls:'muted'},String(i+1)),E('td',{cls:'nm'+(t.exists===false?' miss':'')},'☰ '+t.path),
   E('td',{cls:'ac'},E('button',{cls:'sm go',title:'Играть с этого трека',onclick:()=>playPlAt(i)},'▶'),' ',E('button',{cls:'sm',title:'Выше',disabled:i===0?'':null,onclick:()=>mv(i,-1)},'▲'),' ',E('button',{cls:'sm',title:'Ниже',disabled:i===plTracks.length-1?'':null,onclick:()=>mv(i,1)},'▼'),' ',E('button',{cls:'sm del',title:'Убрать',onclick:()=>{plTracks.splice(i,1);plDirty=true;renderPl()}},'✖')));tb.append(tr)});
 if(!plTracks.length)tb.append(E('tr',{},E('td',{cls:'muted'},'Пусто')));b.append(E('table',{cls:'list ptab'},tb))}
function mv(i,d){const j=i+d;[plTracks[i],plTracks[j]]=[plTracks[j],plTracks[i]];plDirty=true;renderPl()}
async function savePl(){try{const r=await post('/api/playlist/save',{name:curPl,tracks:plTracks.map(t=>t.path)});plDirty=false;toast('Сохранено, треков: '+r.count);openPl(curPl,true)}catch(e){toast(e.message,1)}}
async function playPl(){if(plDirty&&!confirm('Есть несохранённые изменения. Играть сохранённую версию?'))return;try{await post('/api/playlist/play',{name:curPl});toast('Играет: '+curPl)}catch(e){toast(e.message,1)}}
async function delPl(){if(!confirm('Удалить плейлист «'+curPl+'» в корзину?'))return;try{await post('/api/playlist/delete',{name:curPl});toast('Плейлист в корзине');curPl=null;plDirty=false;renderPl();$('#pled').innerHTML='<p class="muted">Плейлист удалён.</p>';loadPls()}catch(e){toast(e.message,1)}}
$('#bNewPl').onclick=async()=>{const n=await askText('Название нового плейлиста:','');if(!n)return;try{const r=await post('/api/playlist/create',{name:n});await loadPls();openPl(r.name,true)}catch(e){toast(e.message,1)}};
async function addToPl(ps){let pls;try{pls=(await api('/api/playlists')).playlists}catch(e){return toast(e.message,1)}if(!pls.length){toast('Сначала создайте плейлист на вкладке «Плейлисты»',1);return}
 let s;const n=await ask('Добавить в плейлист ('+ps.length+'):',b=>{s=E('select',{size:Math.min(10,pls.length)});for(const p of pls){s.append(E('option',{value:p.name},p.name+' ('+p.count+')'))}if(curPl)s.value=curPl;b.append(s);return()=>s.value});if(!n)return;
 try{if(curPl===n&&plDirty){for(const p of ps)plTracks.push({path:p});renderPl();toast('Добавлено. Не забудьте «Сохранить»')}else{const r=await api('/api/playlist?name='+encodeURIComponent(n));const tr=r.tracks.map(t=>t.path).concat(ps);await post('/api/playlist/save',{name:n,tracks:tr});toast('Добавлено в «'+n+'», треков: '+tr.length);if(curPl===n)openPl(n,true);loadPls()}}catch(e){toast(e.message,1)}}
// ---------- trash
async function loadTrash(){try{const r=await api('/api/trash');const tb=$('#tl');tb.textContent='';for(const it of r.items){tb.append(E('tr',{},E('td',{},(it.kind==='playlist'?'📃 ':'')+(it.dir?'📁 ':'')+it.orig),E('td',{cls:'muted'},it.at),E('td',{cls:'sz'},fmt(it.size)),E('td',{cls:'ac'},E('button',{cls:'sm',onclick:async()=>{try{await post('/api/trash/restore',{id:it.id});toast('Восстановлено');loadTrash()}catch(e){toast(e.message,1)}}},'↩ Восстановить'))))}if(!r.items.length)tb.append(E('tr',{},E('td',{cls:'muted'},'Корзина пуста')))}catch(e){toast(e.message,1)}}
$('#bEmpty').onclick=async()=>{if(!confirm('Очистить корзину навсегда?'))return;try{await post('/api/trash/empty');toast('Корзина очищена');loadTrash();api('/api/status').then(s=>disk(s.disk))}catch(e){toast(e.message,1)}};
// ---------- tabs

// ---------- player
async function playFile(p){try{const r=await post('/api/play/file',{path:p});toast('▶ '+p.split('/').pop());showPlayer(r.player)}catch(e){toast(e.message,1)}}
async function playFolder(p){try{const r=await post('/api/play/folder',{path:p});toast('▶ Папка '+p.split('/').pop()+', треков: '+r.count);showPlayer(r.player)}catch(e){toast(e.message,1)}}
async function enqueue(p){try{const r=await post('/api/queue/add',{path:p});toast('Добавлено в очередь: '+r.count)}catch(e){toast(e.message,1)}}
async function playPlAt(i){if(plDirty){if(!confirm('Сохранить изменения и играть с этого трека?'))return;try{await post('/api/playlist/save',{name:curPl,tracks:plTracks.map(t=>t.path)});plDirty=false}catch(e){return toast(e.message,1)}}
 try{const r=await post('/api/playlist/play',{name:curPl,pos:i});toast('▶ '+curPl+' с трека '+(i+1));showPlayer(r.player)}catch(e){toast(e.message,1)}}
function showPlayer(p){if(!p)return;const t=$('#ptitle');
 if(p.state==='playing'||p.state==='paused'){t.textContent='';t.append(E('span',{cls:'ptt'},(p.state==='playing'?'▶ ':'⏸ ')+(p.title||p.file)),E('small',{},(p.elapsed||'')+' / '+(p.duration||'')+'  ·  '+(p.pos||'')+'/'+(p.len||'')))}
 else t.textContent=p.state==='unavailable'?'Плеер недоступен':'⏹ Остановлено'+(p.len?' · в очереди '+p.len:'');
 $('#pToggle').textContent=p.state==='playing'?'⏸':'▶';$('#pVol').textContent=p.volume==null?'':p.volume+'%';if(p.volume!=null&&!volBusy()){$('#pVolSlider').value=p.volume;volPaint()}}
// volume slider: send while dragging (debounced 200 ms) and on release; polling does not move it meanwhile
let volDrag=false,volTimer=null,volSentAt=0;
function volPaint(){const sl=$('#pVolSlider');sl.style.setProperty('--v',sl.value+'%')}
function volBusy(){return volDrag||volTimer!==null||Date.now()-volSentAt<2500}
function volSend(){volTimer=null;volSentAt=Date.now();const v=+$('#pVolSlider').value;$('#pVol').textContent=v+'%';post('/api/volume',{value:v}).catch(e=>toast(e.message,1))}
(function(){const sl=$('#pVolSlider');
 sl.addEventListener('pointerdown',()=>{volDrag=true});
 volPaint();sl.addEventListener('input',()=>{volDrag=true;volPaint();$('#pVol').textContent=sl.value+'%';clearTimeout(volTimer);volTimer=setTimeout(volSend,200)});
 const end=()=>{if(!volDrag)return;volDrag=false;clearTimeout(volTimer);volSend()};
 sl.addEventListener('change',end);sl.addEventListener('pointerup',end);sl.addEventListener('pointercancel',end);
})();
let pBusy=false;
async function pollPlayer(){if(pBusy||document.hidden)return;pBusy=true;try{const s=await api('/api/status');showPlayer(s.player);disk(s.disk)}catch(e){}finally{pBusy=false}}
async function pcmd(c,b){try{const r=await post('/api/player/'+c,b||{});showPlayer(r.player)}catch(e){toast(e.message,1)}}
$('#pPrev').onclick=()=>pcmd('prev');$('#pNext').onclick=()=>pcmd('next');$('#pStop').onclick=()=>pcmd('stop');$('#pToggle').onclick=()=>pcmd('toggle');
$('#pVolDn').onclick=()=>pcmd('volume',{delta:-5});$('#pVolUp').onclick=()=>pcmd('volume',{delta:5});
setInterval(pollPlayer,2000);pollPlayer();
// ---------- player actions for the current track: add to playlist, remove from queue, queue panel
let curPlayer=null;
const _showPlayer0=showPlayer;
showPlayer=function(p){_showPlayer0(p);if(!p)return;curPlayer=p;const on=!!p.file&&(p.state==='playing'||p.state==='paused');
 for(const id of ['#pAddPl','#pUnq','#pmAddPl','#pmUnq','#pmTrash'])$(id).disabled=!on;
 if(!$('#qpanel').hidden)renderQueueSoon()};
function curFile(){return curPlayer&&curPlayer.file&&(curPlayer.state==='playing'||curPlayer.state==='paused')?curPlayer.file:null}
async function addCurrentToPl(){const f=curFile();if(!f)return toast('Сейчас ничего не играет',1);
 let pls;try{pls=(await api('/api/playlists')).playlists}catch(e){return toast(e.message,1)}
 let s,nw;
 const n=await ask('➕ В плейлист: '+f.split('/').pop(),b=>{
  s=E('select',{size:Math.min(8,Math.max(3,pls.length))});
  for(const p of pls)s.append(E('option',{value:p.name},'📃 '+p.name+' ('+p.count+')'));
  s.append(E('option',{value:'\u0000new'},'✨ Новый плейлист…'));
  if(pls.length){s.value=pls.some(p=>p.name===curPl)?curPl:pls[0].name}else s.value='\u0000new';
  nw=E('input',{placeholder:'Имя нового плейлиста',style:'width:100%;margin-top:10px'});
  const upd=()=>{nw.style.display=s.value==='\u0000new'?'':'none'};s.onchange=upd;upd();
  b.append(s,nw);setTimeout(()=>{if(s.value==='\u0000new')nw.focus()},50);
  nw.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();$('#dlg').close('ok')}};
  return()=>({sel:s.value,name:nw.value.trim()})});
 if(!n)return;
 try{
  if(n.sel==='\u0000new'){if(!n.name)return toast('Введите имя плейлиста',1);
   await post('/api/playlist/create',{name:n.name,tracks:[f]});toast('Создан плейлист «'+n.name+'», добавлен текущий трек');loadPls();loadBoot()}
  else{if(curPl===n.sel&&plDirty){plTracks.push({path:f});renderPl();toast('Добавлено. Не забудьте «Сохранить»')}
   else{const r=await api('/api/playlist?name='+encodeURIComponent(n.sel));const tr=r.tracks.map(t=>t.path);tr.push(f);await post('/api/playlist/save',{name:n.sel,tracks:tr});toast('Добавлено в «'+n.sel+'», треков: '+tr.length);if(curPl===n.sel)openPl(n.sel,true);loadPls()}}
 }catch(e){toast(e.message,1)}}
async function removeCurrentFromQueue(){const f=curFile();if(!f)return toast('Сейчас ничего не играет',1);
 if(!confirm('Убрать из очереди: '+f.split('/').pop()+'?'))return;
 try{const r=await post('/api/queue/remove',{current:true,path:f});toast('Убрано из очереди: '+r.removed.split('/').pop());showPlayer(r.player);if(!$('#qpanel').hidden)loadQueue()}catch(e){toast(e.message,1)}}
let qTimer=null,panelMode='folder',panelFolder=null,panelHideT=null;
function panelOpen(){return !$('#qpanel').hidden}
function renderQueueSoon(){clearTimeout(qTimer);qTimer=setTimeout(()=>{if(panelOpen())refreshPanel(false)},300)}
function joinp(d,n){return d?d+'/'+n:n}
function parentOf(f){const i=f.lastIndexOf('/');return i<0?'':f.slice(0,i)}
async function addPathToPl(f){
 let pls;try{pls=(await api('/api/playlists')).playlists}catch(e){return toast(e.message,1)}
 let s,nw;
 const n=await ask('➕ В плейлист: '+f.split('/').pop(),b=>{
  s=E('select',{size:Math.min(8,Math.max(3,pls.length))});
  for(const p of pls)s.append(E('option',{value:p.name},'📃 '+p.name+' ('+p.count+')'));
  s.append(E('option',{value:'\u0000new'},'✨ Новый плейлист…'));
  if(pls.length){s.value=pls.some(p=>p.name===curPl)?curPl:pls[0].name}else s.value='\u0000new';
  nw=E('input',{placeholder:'Имя нового плейлиста',style:'width:100%;margin-top:10px'});
  const upd=()=>{nw.style.display=s.value==='\u0000new'?'':'none'};s.onchange=upd;upd();
  b.append(s,nw);setTimeout(()=>{if(s.value==='\u0000new')nw.focus()},50);
  nw.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();$('#dlg').close('ok')}};
  return()=>({sel:s.value,name:nw.value.trim()})});
 if(!n)return;
 try{
  if(n.sel==='\u0000new'){if(!n.name)return toast('Введите имя плейлиста',1);
   await post('/api/playlist/create',{name:n.name,tracks:[f]});toast('Создан плейлист «'+n.name+'», трек добавлен');loadPls();loadBoot()}
  else{if(curPl===n.sel&&plDirty){plTracks.push({path:f});renderPl();toast('Добавлено. Не забудьте «Сохранить»')}
   else{const r=await api('/api/playlist?name='+encodeURIComponent(n.sel));const tr=r.tracks.map(t=>t.path);tr.push(f);await post('/api/playlist/save',{name:n.sel,tracks:tr});toast('Добавлено в «'+n.sel+'», треков: '+tr.length);if(curPl===n.sel)openPl(n.sel,true);loadPls()}}
 }catch(e){toast(e.message,1)}}
addCurrentToPl=async function(){const f=curFile();if(!f)return toast('Сейчас ничего не играет',1);return addPathToPl(f)};
async function enqueuePath(f){try{const r=await post('/api/queue/add',{path:f});toast('Добавлено в очередь: '+f.split('/').pop())}catch(e){toast(e.message,1)}}
function renderCrumbs(d){const c=$('#qcrumbs');c.textContent='';if(panelMode!=='folder')return;
 c.append(E('button',{onclick:()=>openFolder('')},'🏠 Медиатека'));
 let acc='';for(const part of (d?d.split('/'):[])){acc=joinp(acc,part);const a=acc;c.append(' / ',E('button',{onclick:()=>openFolder(a)},part))}}
async function openFolder(d){panelFolder=d;await renderFolder(true)}
async function renderFolder(scroll){const d=panelFolder==null?'':panelFolder;let r;
 const g=panelRenderGen;
 try{r=await api('/api/list?path='+encodeURIComponent(d))}catch(e){if(panelStale(g))return;$('#qlist').textContent='';$('#qlist').append(E('p',{cls:'muted',style:'padding:8px'},'Папка недоступна: '+e.message));return}
 if(panelStale(g)||panelMode!=='folder')return;
 renderCrumbs(d);
 const b=$('#qlist');const top=b.scrollTop;b.textContent='';
 const cf=curFile();
 const nd=(r.dirs||[]).length, nf=(r.files||[]).filter(f=>f.audio).length;
 $('#qcount').textContent=(nd?nd+' пап. ':'')+nf+' тр.';
 if(d)b.append(E('div',{cls:'qrow f'},E('span',{cls:'qt',onclick:()=>openFolder(parentOf(d))},'⬆ ..')));
 for(const dd of (r.dirs||[])){const p=joinp(d,dd.name);b.append(E('div',{cls:'qrow f'},E('span',{cls:'qt',onclick:()=>openFolder(p)},'📁 '+dd.name),E('span',{cls:'fsz'},(dd.count!=null?dd.count+' шт.':'')),
   E('button',{cls:'sm go',title:'Играть папку',onclick:()=>playFolder(p)},'▶'),E('button',{cls:'sm',title:'Добавить папку в очередь',onclick:()=>enqueuePath(p)},'⊕')))}
 for(const f of (r.files||[])){if(!f.audio)continue;const p=joinp(d,f.name);const cur=cf===p;
  b.append(E('div',{cls:'qrow f'+(cur?' cur':''),'data-cur':cur?'1':''},E('span',{cls:'qt',title:p,onclick:()=>playFile(p)},(cur?'▶ ':'🎵 ')+f.name),E('span',{cls:'fsz'},fmt(f.size)),
   E('button',{cls:'sm go',title:'Играть',onclick:()=>playFile(p)},'▶'),E('button',{cls:'sm',title:'В очередь',onclick:()=>enqueuePath(p)},'⊕'),
   E('button',{cls:'sm',title:'В плейлист',onclick:()=>addPathToPl(p)},'➕'),
   NARROW_ROWS()?E('button',{cls:'sm rowmore',title:'Ещё действия','aria-label':'Ещё действия',onclick:e=>{e.stopPropagation();openRowMenu(e.currentTarget,p,[])}},'⋯'):trashBtn(p)))}
 if(!nd&&!nf&&!d)b.append(E('p',{cls:'muted',style:'padding:8px'},'Пусто'));
 if(scroll){const c=b.querySelector('.qrow.cur');if(c)c.scrollIntoView({block:'center'});else b.scrollTop=0}else b.scrollTop=top}
async function loadQueue(scroll){const g=panelRenderGen;let r;try{r=await api('/api/queue')}catch(e){return toast(e.message,1)}
 if(panelStale(g)||panelMode!=='queue')return;
 $('#qcrumbs').textContent='';
 const b=$('#qlist');const top=b.scrollTop;b.textContent='';$('#qcount').textContent=r.items.length+' тр.';
 r.items.forEach(it=>{const cur=it.pos===r.current;
  const name=E('span',{cls:'qt',title:it.path,onclick:()=>jumpQueue(it.pos)},(cur?(r.state==='paused'?'⏸ ':'▶ '):'')+it.title);
  b.append(E('div',{cls:'qrow'+(cur?' cur':'')},E('span',{cls:'qn'},String(it.pos)),name,
   E('button',{cls:'sm go',title:'Играть этот трек',onclick:()=>jumpQueue(it.pos)},'▶'),
   ...(NARROW_ROWS()?[E('button',{cls:'sm rowmore',title:'Ещё действия','aria-label':'Ещё действия',onclick:e=>{e.stopPropagation();openRowMenu(e.currentTarget,it.path,[{label:'➕ В плейлист',fn:()=>addPathToPl(it.path)},{label:'✖ Убрать из очереди',fn:()=>removeQueueAt(it)}])}},'⋯')]
    :[E('button',{cls:'sm',title:'В плейлист',onclick:()=>addPathToPl(it.path)},'➕'),
      E('button',{cls:'sm del',title:'Убрать из очереди','aria-label':'Убрать из очереди',onclick:()=>removeQueueAt(it)},'✖'),trashBtn(it.path)])))});
 if(NARROW_ROWS())b.querySelectorAll('.qrow').forEach(x=>x.classList.add('qm'));
 if(!r.items.length)b.append(E('p',{cls:'muted',style:'padding:8px'},'Очередь пуста'));
 if(scroll){const c=b.querySelector('.qrow.cur');if(c)c.scrollIntoView({block:'center'})}else b.scrollTop=top}
// ---------- delete a track from the device: move to Корзина (never permanent)
async function trashTrack(path){
 const nm=path.split('/').pop();
 const ok=await ask('Переместить в корзину файл '+nm+'?',b=>{b.append(E('p',{cls:'muted',style:'margin:0;font-size:14.5px;overflow-wrap:anywhere'},path),E('p',{cls:'muted',style:'margin:8px 0 0;font-size:14.5px'},'Файл будет убран из очереди. Восстановить его можно во вкладке «Корзина».'));$('#dlgok').textContent='🗑 В корзину';return()=>true});
 $('#dlgok').textContent='OK';
 if(!ok)return;
 try{const r=await post('/api/track/trash',{path:path});toast('В корзину: '+nm+(r.removed_from_queue?' · убрано из очереди: '+r.removed_from_queue:''));showPlayer(r.player);
  if(panelOpen())refreshPanel(false);load(cur);loadTrash();loadPls();refreshFileSearch()}catch(e){toast(e.message,1)}}
let rowMenuEl=null;
function closeRowMenu(){if(rowMenuEl){rowMenuEl.remove();rowMenuEl=null}}
function openRowMenu(btn,path,extra){closeRowMenu();closeMore();
 const m=E('div',{cls:'rowmenu'},E('div',{cls:'pmh'},path.split('/').pop()));
 for(const x of (extra||[]))m.append(E('button',{onclick:()=>{closeRowMenu();x.fn()}},x.label));
 m.append(E('button',{cls:'bad',title:'Удалить с устройства (в корзину)',onclick:()=>{closeRowMenu();trashTrack(path)}},'🗑 Удалить с устройства (в корзину)'));
 document.body.append(m);rowMenuEl=m;
 const r=btn.getBoundingClientRect(),mw=m.offsetWidth,mh=m.offsetHeight;
 let left=Math.min(window.innerWidth-mw-8,Math.max(8,r.right-mw));
 let top=r.bottom+4;if(top+mh>window.innerHeight-8)top=Math.max(8,r.top-mh-4);
 m.style.left=left+'px';m.style.top=top+'px'}
document.addEventListener('click',e=>{if(rowMenuEl&&!e.target.closest('.rowmenu')&&!e.target.closest('.rowmore'))closeRowMenu()});
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeRowMenu()});
const NARROW_ROWS=()=>window.innerWidth<=640;
function trashBtn(p){return E('button',{cls:'sm trash',title:'Удалить с устройства (в корзину)','aria-label':'Удалить с устройства (в корзину)',onclick:()=>trashTrack(p)},'🗑')}
let panelGen=0;
async function refreshPanel(scroll){const g=++panelGen;panelRenderGen=g;if(panelMode==='search')await renderPanelSearch(scroll);else if(panelMode==='folder')await renderFolder(scroll);else if(panelMode==='pls')await renderPlsPanel(scroll);else await loadQueue(scroll)}
async function jumpQueue(pos){try{const r=await post('/api/queue/play',{pos:pos});showPlayer(r.player);loadQueue(false)}catch(e){toast(e.message,1)}}
async function removeQueueAt(it){try{const r=await post('/api/queue/remove',{pos:it.pos,path:it.path});toast('Убрано из очереди: '+it.title);showPlayer(r.player);loadQueue(false)}catch(e){toast(e.message,1)}}
function setMode(m){panelMode=m;$('#qTabFolder').classList.toggle('on',m==='folder');$('#qTabQueue').classList.toggle('on',m==='queue');$('#qTabPls').classList.toggle('on',m==='pls');$('#qTabSearch').classList.toggle('on',m==='search');
 if(m==='search'){refreshPanel(true);setTimeout(()=>{const i=$('#pSearchInp');if(i&&window.innerWidth>640)i.focus()},50);return}
 if(m==='folder'){const f=curFile();panelFolder=f?parentOf(f):(panelFolder||'')}
 refreshPanel(true)}
function showPanel(mode){const q=$('#qpanel');closeMore();clearTimeout(panelHideT);q.hidden=false;requestAnimationFrame(()=>q.classList.add('show'));$('#ptitle').classList.add('open');setMode(mode||panelMode)}
function hidePanel(){const q=$('#qpanel');q.classList.remove('show');$('#ptitle').classList.remove('open');clearTimeout(panelHideT);panelHideT=setTimeout(()=>{q.hidden=true},230)}
function togglePanel(mode){if(panelOpen()&&(!mode||mode===panelMode))hidePanel();else showPanel(mode)}
function closeMore(){$('#pmoreMenu').hidden=true}
$('#qTabFolder').onclick=()=>setMode('folder');$('#qTabQueue').onclick=()=>setMode('queue');$('#qTabSearch').onclick=()=>setMode('search');
$('#qTabPls').onclick=()=>{panelPl=null;setMode('pls')};
$('#ptitle').onclick=()=>togglePanel();
$('#ptitle').onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();togglePanel()}};
$('#pQueue').onclick=()=>togglePanel('queue');
$('#pAddPl').onclick=()=>addCurrentToPl();$('#pUnq').onclick=removeCurrentFromQueue;
$('#qClose').onclick=hidePanel;
$('#pMore').onclick=e=>{e.stopPropagation();const m=$('#pmoreMenu');m.hidden=!m.hidden;const f=curFile();$('#pmoreTitle').textContent=f?f.split('/').pop():'Ничего не играет'};
$('#pmAddPl').onclick=()=>{closeMore();addCurrentToPl()};$('#pmUnq').onclick=()=>{closeMore();removeCurrentFromQueue()};$('#pmQueue').onclick=()=>{closeMore();showPanel('queue')};
$('#pmTrash').onclick=()=>{closeMore();const f=curFile();if(!f)return toast('Сейчас ничего не играет',1);trashTrack(f)};
$('#pmNewPl').onclick=async()=>{closeMore();const f=curFile();let inp,cb;
 const n=await ask('＋ Новый плейлист',b=>{inp=E('input',{placeholder:'Название нового плейлиста',style:'width:100%;font-size:17px;padding:8px'});b.append(inp);
  if(f){cb=E('input',{type:'checkbox'});cb.checked=true;b.append(E('label',{style:'display:flex;gap:8px;align-items:center;margin-top:12px'},cb,'Добавить текущий трек: '+f.split('/').pop()))}
  setTimeout(()=>inp.focus(),50);inp.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();$('#dlg').close('ok')}};
  return()=>({name:inp.value.trim(),add:!!(cb&&cb.checked)})});
 if(!n)return;if(!n.name)return toast('Введите имя плейлиста',1);
 try{const r=await post('/api/playlist/create',{name:n.name,tracks:n.add&&f?[f]:[]});toast('Создан плейлист «'+r.name+'»'+(n.add&&f?', добавлен текущий трек':''));loadPls();loadBoot();if(panelOpen()&&panelMode==='pls')refreshPanel(false)}catch(e){toast(e.message,1)}};
document.addEventListener('click',e=>{if(!$('#pmoreMenu').hidden&&!e.target.closest('#pmoreMenu'))closeMore()});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){closeMore();if(panelOpen())hidePanel()}});
(function(){const pl=$('#player'),f=()=>document.documentElement.style.setProperty('--ph',pl.offsetHeight+'px');f();if(window.ResizeObserver)new ResizeObserver(f).observe(pl);else addEventListener('resize',f)})();
// ---------- playlist playback from any playlist list
async function playPlaylistByName(n,pos){try{const body={name:n};if(pos!=null)body.pos=pos;const r=await post('/api/playlist/play',body);
 if(r.ok===false)toast('Плейлист «'+n+'» загружен, но играть нечего (нет доступных треков?)',1);else toast(pos!=null?'▶ '+n+' с трека '+(pos+1):'▶ Играет плейлист: '+n);
 showPlayer(r.player);if(panelOpen())refreshPanel(false)}catch(e){toast(e.message,1)}}
async function appendPlaylistByName(n){try{const r=await post('/api/playlist/append',{name:n});toast('Добавлено в очередь: «'+n+'», треков: '+r.added);if(panelOpen())refreshPanel(false)}catch(e){toast(e.message,1)}}
let panelPl=null;
async function newPlFromPanel(){const n=await askText('Название нового плейлиста:','');if(!n)return;
 try{const r=await post('/api/playlist/create',{name:n});toast('Создан плейлист «'+r.name+'»');panelPl=null;await renderPlsPanel(false);loadPls();loadBoot()}catch(e){toast(e.message,1)}}
async function saveQueueAsPl(){let q;try{q=await api('/api/queue')}catch(e){return toast(e.message,1)}
 if(!q.items.length)return toast('Очередь пуста',1);
 const n=await askText('Сохранить очередь ('+q.items.length+' тр.) как плейлист. Название:','');if(!n)return;
 try{const r=await post('/api/playlist/create',{name:n,tracks:q.items.map(it=>it.path)});toast('Очередь сохранена как плейлист «'+r.name+'», треков: '+q.items.length);panelPl=null;await renderPlsPanel(false);loadPls();loadBoot()}catch(e){toast(e.message,1)}}
async function renderPlsPanel(scroll){if(panelPl!=null)return renderPlTracks(scroll);
 const c=$('#qcrumbs');c.textContent='';
 const g=panelRenderGen;
 let r;try{r=await api('/api/playlists')}catch(e){return toast(e.message,1)}
 if(panelStale(g)||panelMode!=='pls'||panelPl!=null)return;
 const b=$('#qlist');const top=b.scrollTop;b.textContent='';$('#qcount').textContent=r.playlists.length+' пл.';
 b.append(E('div',{cls:'pltools'},E('button',{cls:'pri',onclick:newPlFromPanel},'＋ Новый плейлист'),E('button',{onclick:saveQueueAsPl,title:'Сохранить текущую очередь как плейлист'},'💾 Очередь → плейлист')));
 for(const p of r.playlists){const n=p.name;
  b.append(E('div',{cls:'qrow p'},E('span',{cls:'qt plopen',title:'Открыть треки плейлиста «'+n+'»',onclick:()=>{panelPl=n;renderPlsPanel(true)}},'📃 '+n),
   E('span',{cls:'badge'},String(p.count)),
   E('button',{cls:'sm go plplay',title:'Играть плейлист (заменит очередь)',onclick:()=>playPlaylistByName(n)},'▶'),
   E('button',{cls:'sm',title:'Добавить плейлист в конец очереди',onclick:()=>appendPlaylistByName(n)},'⊕')))}
 if(!r.playlists.length)b.append(E('p',{cls:'muted',style:'padding:8px'},'Плейлистов нет'));
 if(scroll)b.scrollTop=0;else b.scrollTop=top}
async function renderPlTracks(scroll){const n=panelPl;
 const g=panelRenderGen;
 let r;try{r=await api('/api/playlist?name='+encodeURIComponent(n))}catch(e){panelPl=null;return renderPlsPanel(true)}
 if(panelStale(g)||panelMode!=='pls'||panelPl!==n)return;
 const c=$('#qcrumbs');c.textContent='';
 c.append(E('button',{onclick:()=>{panelPl=null;renderPlsPanel(true)}},'📃 Плейлисты'),' / ',E('b',{},n),' ',
  E('button',{cls:'go',title:'Играть плейлист с начала',onclick:()=>playPlaylistByName(n)},'▶ Играть'),
  E('button',{title:'Добавить плейлист в конец очереди',onclick:()=>appendPlaylistByName(n)},'⊕ В очередь'));
 const b=$('#qlist');const top=b.scrollTop;b.textContent='';$('#qcount').textContent=r.tracks.length+' тр.';
 const cf=curFile();let curIdx=-1;if(cf)curIdx=r.tracks.findIndex(t=>t.path===cf);
 r.tracks.forEach((t,i)=>{const cur=i===curIdx;const title=t.path.split('/').pop().replace(/\.[^.]+$/,'');
  b.append(E('div',{cls:'qrow'+(cur?' cur':'')},E('span',{cls:'qn'},String(i+1)),
   E('span',{cls:'qt',title:t.path+(t.exists===false?' (файл не найден)':''),style:t.exists===false?'opacity:.5':null,onclick:()=>playPlaylistByName(n,i)},(cur?'▶ ':'')+title),
   E('button',{cls:'sm go',title:'Играть плейлист с этого трека',onclick:()=>playPlaylistByName(n,i)},'▶'),
   E('button',{cls:'sm',title:'В плейлист',onclick:()=>addPathToPl(t.path)},'➕')))});
 if(!r.tracks.length)b.append(E('p',{cls:'muted',style:'padding:8px'},'Плейлист пуст'));
 if(scroll){const x=b.querySelector('.qrow.cur');if(x)x.scrollIntoView({block:'center'});else b.scrollTop=0}else b.scrollTop=top}
function refreshFileSearch(){const i=$('#fileSearch');if(i&&i.value.trim()&&!$('#searchRes').hidden)runSearch(i.value,$('#searchRes'),refreshFileSearch)}
// ---------- search across the library (file name + tags), case-insensitive, Cyrillic OK
let searchSeq=0, panelSearchQ='', panelRenderGen=0;
function panelStale(g){return g!==panelRenderGen}
async function playSearchHit(p){try{const r=await post('/api/search/play',{path:p});toast('▶ '+p.split('/').pop());showPlayer(r.player)}catch(e){toast(e.message,1)}}
function searchRow(it,rerender){const cf=curFile();const cur=cf===it.path;
 const sub=[it.artist,it.album,it.folder].filter(Boolean).join(' · ');
 const info=E('span',{cls:'sinfo',title:it.path,onclick:()=>playSearchHit(it.path)},E('div',{cls:'st'},(cur?'▶ ':'🎵 ')+(it.title||it.name)),E('div',{cls:'ss'},(it.title&&it.title!==it.name?it.name+' · ':'')+sub));
 const more=E('button',{cls:'sm rowmore',title:'Ещё действия','aria-label':'Ещё действия',onclick:e=>{e.stopPropagation();openRowMenu(e.currentTarget,it.path,[{label:'➕ В плейлист',fn:()=>addPathToPl(it.path)}],rerender)}},'⋯');
 const row=E('div',{cls:'qrow s'+(cur?' cur':'')},info,E('button',{cls:'sm go',title:'Играть сейчас',onclick:()=>playSearchHit(it.path)},'▶'),E('button',{cls:'sm',title:'Добавить в конец очереди',onclick:()=>enqueuePath(it.path)},'⊕'));
 if(NARROW_ROWS())row.append(more);else row.append(E('button',{cls:'sm',title:'В плейлист',onclick:()=>addPathToPl(it.path)},'➕'),E('button',{cls:'sm trash',title:'Удалить с устройства (в корзину)','aria-label':'Удалить с устройства (в корзину)',onclick:()=>trashTrack(it.path)},'🗑'));
 return row}
async function runSearch(qstr,box,rerender,keepOld){const seq=++searchSeq;qstr=(qstr||'').trim();
 if(qstr.length<2){box.textContent='';box.append(E('p',{cls:'shead'},qstr?'Введите хотя бы 2 символа':'Введите имя файла, исполнителя или альбом'));return}
 let r;try{r=await api('/api/search?q='+encodeURIComponent(qstr))}catch(e){if(seq===searchSeq){box.textContent='';box.append(E('p',{cls:'shead'},'Ошибка поиска: '+e.message))}return}
 if(seq!==searchSeq)return;
 if(keepOld&&box.dataset.q===qstr&&box.querySelector('.qrow.s'))return;
 box.dataset.q=qstr;
 box.textContent='';
 box.append(E('div',{cls:'shead'},r.total?(r.truncated?'Показаны первые '+r.items.length+' из '+r.total:'Найдено: '+r.total):'Ничего не найдено'));
 for(const it of r.items)box.append(searchRow(it,rerender))}
function debounce(fn,ms){let t=null;return(...a)=>{clearTimeout(t);t=setTimeout(()=>fn(...a),ms)}}
(function(){const inp=$('#fileSearch'),clr=$('#fileSearchClear'),res=$('#searchRes'),body=$('#filesBody');
 const upd=()=>{const q=inp.value.trim();clr.hidden=!inp.value;const on=q.length>0;res.hidden=!on;body.hidden=on;if(on)runSearch(q,res,()=>upd())};
 inp.addEventListener('input',debounce(upd,300));
 inp.addEventListener('keydown',e=>{if(e.key==='Escape'){inp.value='';upd()}});
 clr.onclick=()=>{inp.value='';upd();inp.focus()};
})();
async function renderPanelSearch(scroll){$('#qcrumbs').textContent='';$('#qcount').textContent='';
 const b=$('#qlist');
 let inp=$('#pSearchInp'),out=b.querySelector('.sres');
 if(!inp||!out||!b.contains(inp)){
  b.textContent='';
  inp=E('input',{type:'search',id:'pSearchInp',placeholder:'🔍 Поиск: имя, исполнитель, альбом',autocomplete:'off',enterkeyhint:'search','aria-label':'Поиск'});
  inp.value=panelSearchQ;
  out=E('div',{cls:'sres'});
  b.append(E('div',{cls:'psearch'},inp),out);
  inp.addEventListener('input',debounce(()=>{panelSearchQ=inp.value;runSearch(inp.value,out,()=>renderPanelSearch(false))},300));
  await runSearch(panelSearchQ,out,()=>renderPanelSearch(false));return}
 // already built: keep the input (focus, typed text) and just refresh the results
 panelSearchQ=inp.value;
 await runSearch(panelSearchQ,out,()=>renderPanelSearch(false),true)}
// ---------- boot playlist
async function loadBoot(){try{const r=await api('/api/boot');const s=$('#bootSel');s.textContent='';s.append(E('option',{value:'auto'},'Авто (как сейчас: USB → продолжить)'));for(const n of r.playlists)s.append(E('option',{value:n},'📃 '+n));s.value=r.boot;if(s.value!==r.boot)s.value='auto';
 $('#bootHint').textContent=(r.boot==='auto'?'':'При включении без флешки будет играть «'+r.boot+'». ')+'Флешка, если вставлена, всегда важнее.'}catch(e){toast(e.message,1)}}
$('#bootSel').onchange=async e=>{try{const r=await post('/api/boot',{name:e.target.value});toast(r.boot==='auto'?'При запуске: авто':'При запуске: '+r.boot);loadBoot()}catch(e){toast(e.message,1)}};
function switchTab(t){document.querySelectorAll('.tab').forEach(b=>b.classList.toggle('on',b.dataset.t===t));for(const s of ['files','pl','trash'])$('#'+s).hidden=s!==t;if(t==='pl'){loadPls();loadBoot()}if(t==='trash')loadTrash();if(t==='files')load(cur)}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>switchTab(b.dataset.t));
load('');
</script></body></html>
"""


def main():
    os.makedirs(TRASH, mode=0o750, exist_ok=True)
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    sys.stderr.write("vika-audio-web on port %d\n" % PORT)
    srv.serve_forever()


if __name__ == "__main__":
    main()
