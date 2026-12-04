"""Read-only disk browsing. Index directory totals once and list only a viewed level."""
import hashlib
import json
import os
import sqlite3
import stat
from collections import defaultdict
from contextlib import closing
from heapq import heappush, heapreplace
from pathlib import Path
from uuid import uuid4

from .actions import _directory

INDEX_NAME = "space-index.sqlite3"
INDEX_GLOB = "space-index-*.sqlite3"
INDEX_LIMIT = 4
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class LargestFiles:
    """Keep a bounded file ranking while inventory walks already-authorized locations."""
    limit = 50

    def __init__(self):
        self.entries = []

    def add(self, path, size):
        if size <= 0 or (len(self.entries) == self.limit and size < self.entries[0][0]):
            return
        item = size, str(path)
        if len(self.entries) < self.limit:
            heappush(self.entries, item)
        elif item > self.entries[0]:
            heapreplace(self.entries, item)

    def rows(self):
        return [{"bytes": size, "path": path} for size, path in sorted(self.entries, reverse=True)]


def _hidden():
    return {".Trash", ".Trashes", f".lumen-vault-{os.getuid()}"}


def _identity(info):
    return info.st_dev, info.st_ino


def _sorted_children(rows):
    return sorted(rows, key=lambda row: (row["link"], -row["bytes"], row["name"].casefold(), row["name"]))


def _row(path, size, directory=False, partial=False, link=False):
    return dict(path=str(path), name=path.name, directory=directory, bytes=size, partial=partial, link=link)


def _measure_subtree(fd, path, parent, home_device, blocked, hidden, owners, directories, depth=0):
    info = os.fstat(fd)
    total, gaps = 0, 0
    excluded_names = blocked.get(path, ())
    try:
        with os.scandir(fd) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                if entry.name in hidden or entry.name in excluded_names:
                    continue
                try:
                    file = entry.stat(follow_symlinks=False)
                    if file.st_dev != home_device:
                        gaps += 1
                        continue
                    if stat.S_ISREG(file.st_mode):
                        if file.st_nlink > 1:
                            if _identity(file) in owners:
                                continue
                            owners[_identity(file)] = str(path / entry.name)
                        size = file.st_blocks * 512
                        total += size
                        if size > 0:
                            yield str(path / entry.name), size, file.st_mtime_ns // 1_000_000_000
                    elif stat.S_ISDIR(file.st_mode):
                        if depth >= 512:
                            gaps += 1
                            continue
                        subfd = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=fd)
                        try:
                            if _identity(os.fstat(subfd)) != _identity(file):
                                gaps += 1
                                continue
                            occupied, missed = yield from _measure_subtree(
                                subfd, path / entry.name, path, home_device, blocked, hidden, owners, directories, depth + 1
                            )
                            total += occupied
                            gaps += missed
                        finally:
                            os.close(subfd)
                except OSError:
                    gaps += 1
    except OSError:
        gaps += 1
    directories.append((str(path), str(parent), *map(str, _identity(info)), info.st_mtime_ns, info.st_ctime_ns, total, gaps))
    return total, gaps


def invalidate(state):
    (state / INDEX_NAME).unlink(missing_ok=True)
    for file in state.glob(INDEX_GLOB):
        file.unlink(missing_ok=True)


def _index_file(state, root):
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    return state / f"space-index-{key}.sqlite3"


def build_index(state, path, excluded=()):
    root = Path(path)
    if not root.is_absolute():
        raise ValueError("请选择有效目录")
    try:
        normalized = root.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ValueError("所选位置已断开或无法读取，请重新选择") from error
    if normalized != root or not root.is_dir():
        raise ValueError("请选择有效目录")
    blocked = set(map(Path, excluded))
    hidden = _hidden()
    if any(p in blocked or p.name in hidden for p in (root, *root.parents)):
        raise ValueError("当前目录已排除或受到保护")
    excluded_names = defaultdict(set)
    for item in blocked:
        excluded_names[item.parent].add(item.name)

    # The completed index is swapped atomically. Cancelled scans leave the old snapshot available.
    staging = state / ".space-index-building"
    staging.unlink(missing_ok=True)
    os.close(os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    directories, owners = [], {}
    try:
        with closing(sqlite3.connect(staging)) as db, db:
            db.execute("PRAGMA journal_mode=OFF")
            db.executescript("""
                CREATE TABLE directories(
                    path TEXT PRIMARY KEY, parent TEXT, device TEXT, inode TEXT, modified INTEGER, changed INTEGER,
                    occupied INTEGER, gaps INTEGER
                );
                CREATE INDEX children ON directories(parent);
                CREATE TABLE links(device TEXT, inode TEXT, owner TEXT, PRIMARY KEY(device, inode));
                CREATE TABLE metadata(root TEXT, excluded TEXT, device TEXT, inode TEXT, filesystem TEXT, snapshot TEXT);
                CREATE TABLE files(path TEXT, size INTEGER, modified INTEGER);
            """)
            with _directory(root) as fd:
                info = os.fstat(fd)
                filesystem = str(os.fstatvfs(fd).f_fsid)
                db.executemany("INSERT INTO files VALUES (?, ?, ?)", _measure_subtree(
                    fd, root, root.parent, info.st_dev, excluded_names, hidden, owners, directories
                ))
            db.execute("CREATE INDEX file_size ON files(size)")
            db.execute("CREATE INDEX file_modified ON files(modified)")
            db.executemany("INSERT INTO directories VALUES (?, ?, ?, ?, ?, ?, ?, ?)", directories)
            db.executemany("INSERT INTO links VALUES (?, ?, ?)",
                           ((str(dev), str(ino), owner) for (dev, ino), owner in owners.items()))
            db.execute("INSERT INTO metadata VALUES (?, ?, ?, ?, ?, ?)", (
                str(root), json.dumps(sorted(map(str, blocked))), *map(str, _identity(info)), filesystem, uuid4().hex
            ))
        target = _index_file(state, root)
        os.replace(staging, target)
        (state / INDEX_NAME).unlink(missing_ok=True)
        previous = [file for file in state.glob(INDEX_GLOB) if file != target]
        previous.sort(key=lambda file: file.stat().st_mtime_ns, reverse=True)
        for file in previous[INDEX_LIMIT - 1:]:
            file.unlink(missing_ok=True)
    finally:
        staging.unlink(missing_ok=True)


def read_level(state, path, *, scope=None, validate=True):
    target = Path(path)
    if not target.is_absolute():
        return None
    roots = (Path(scope),) if scope is not None else (target, *target.parents)
    for root in roots:
        if target == root or root in target.parents:
            level = _read_index(_index_file(state, root), root, target, validate)
            if level is not None:
                return level
    return None


def _verified_scope(db, root):
    stored = db.execute("SELECT excluded, device, inode, filesystem, snapshot FROM metadata WHERE root=?",
                        (str(root),)).fetchone()
    if stored is None:
        return None
    _, device, inode, filesystem, _ = stored
    with _directory(root) as fd:
        volume = os.fstatvfs(fd)
        if tuple(map(str, _identity(os.fstat(fd)))) != (device, inode) or str(volume.f_fsid) != filesystem:
            return None
    return stored, volume


def _ranking_page(db, bounds=(), offset=0):
    where = " WHERE " + " AND ".join(clause for clause, _ in bounds) if bounds else ""
    page_size = LargestFiles.limit
    rows = db.execute("SELECT path,size,modified FROM files" + where +
                      " ORDER BY size DESC, rowid DESC LIMIT ? OFFSET ?",
                      (*(value for _, value in bounds), page_size + 1, offset)).fetchall()
    return dict(files=[dict(path=path, bytes=size, modified=modified) for path, size, modified in rows[:page_size]],
                next_offset=offset + page_size if len(rows) > page_size else None)


def read_file_ranking(state, request):
    scope, snapshot = request.get("scope"), request.get("snapshot")
    if not isinstance(scope, str) or not Path(scope).is_absolute() or not isinstance(snapshot, str):
        raise ValueError("请选择已盘点的目录或磁盘")
    bounds = []
    for key, condition in (("min_bytes", "size >= ?"), ("max_bytes", "size < ?"),
                           ("modified_since", "modified >= ?"), ("modified_before", "modified < ?")):
        if key in request:
            bounds.append((condition, _ranking_value(request[key])))
    offset = _ranking_value(request.get("offset", 0))
    root = Path(scope)
    file = _index_file(state, root)
    if file.is_file():
        try:
            with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
                verified = _verified_scope(db, root)
                if verified is not None and verified[0][-1] == snapshot:
                    return dict(status="ready", **_ranking_page(db, bounds, offset))
        except (OSError, sqlite3.Error):
            pass
    return {"status": "stale"}


def _ranking_value(value):
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("大文件筛选条件无效")
    return value


def _read_index(file, root, target, validate):
    if not file.is_file():
        return None
    try:
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
            verified = _verified_scope(db, root)
            if verified is None:
                return None
            (exclude, root_device, _, _, snapshot), volume = verified
            scope_bytes, scope_gaps = db.execute(
                "SELECT occupied,gaps FROM directories WHERE path=?", (str(root),)
            ).fetchone()
            row = db.execute(
                "SELECT device,inode,modified,changed,gaps FROM directories WHERE path=?", (str(target),)
            ).fetchone()
            if row is None:
                return None
            device, inode, modified, changed, gaps = row
            child_dirs = {
                path: (size, misses) for path, size, misses in db.execute(
                    "SELECT path,occupied,gaps FROM directories WHERE parent=? AND path!=?", (str(target), str(target))
                )
            }
            blocked = set(json.loads(exclude))
            hidden = _hidden()
            children = []
            with _directory(target) as fd:
                now = os.fstat(fd)
                if (str(now.st_dev), str(now.st_ino)) != (device, inode):
                    return None
                if validate and (now.st_mtime_ns, now.st_ctime_ns) != (modified, changed):
                    return None
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if entry.name in hidden:
                            continue
                        child = target / entry.name
                        if str(child) in blocked:
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            gaps += 1
                            continue
                        if str(info.st_dev) != root_device:
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            size, missing = child_dirs.get(str(child), (0, 1))
                            children.append(_row(child, size, directory=True, partial=missing > 0))
                        elif stat.S_ISREG(info.st_mode):
                            size = info.st_blocks * 512
                            if info.st_nlink > 1:
                                link = db.execute("SELECT owner FROM links WHERE device=? AND inode=?",
                                                  tuple(map(str, _identity(info)))).fetchone()
                                if link and link[0] != str(child):
                                    size = 0
                            children.append(_row(child, size))
                        else:
                            children.append(_row(child, 0, link=stat.S_ISLNK(info.st_mode)))
            ranking = _ranking_page(db)
            return dict(path=str(target), scope=str(root), snapshot=snapshot, bytes=sum(row["bytes"] for row in children),
                        scope_bytes=scope_bytes, scope_gaps=scope_gaps,
                        volume=dict(total_bytes=volume.f_frsize * volume.f_blocks,
                                    free_bytes=volume.f_frsize * volume.f_bavail),
                        largest_files=ranking["files"], largest_next_offset=ranking["next_offset"],
                        children=_sorted_children(children), gaps=gaps, indexed_at=file.stat().st_mtime)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None
