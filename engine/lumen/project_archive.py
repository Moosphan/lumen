"""Verified, non-destructive project copies to a separately mounted volume."""
from collections import defaultdict, deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
from urllib.parse import unquote, urljoin, urlsplit
import uuid
from xml.etree.ElementTree import ParseError

from . import actions, integrations
from .scan import _HTML, _small


DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
BLOCK = 1024 * 1024
OPAQUE = {'.prproj', '.drp', '.fcpbundle', '.aep', '.otioz', '.fcpproject'}


class Cancelled(Exception):
    pass


@dataclass(frozen=True)
class Entry:
    signature: tuple
    link: str = ''

    @property
    def mode(self):
        return self.signature[2]

    @property
    def size(self):
        return self.signature[3] if stat.S_ISREG(self.mode) else 0


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _cancelled(cancel):
    if cancel is not None and cancel():
        raise Cancelled()


@contextmanager
def _opened(parent, name, flags, mode=0o600):
    descriptor = os.open(name, flags, mode, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _tree(fd, root, omitted, cancel):
    records = {}
    skipped = []
    device = os.fstat(fd).st_dev

    def visit(parent, path, depth):
        _cancelled(cancel)
        before = _signature(os.fstat(parent))
        records[path] = Entry(before)
        with os.scandir(parent) as directory:
            names = sorted(entry.name for entry in directory)
        for name in names:
            _cancelled(cancel)
            relative = path / name
            if root / relative in omitted:
                skipped.append(str(relative))
                continue
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            stamp = _signature(info)
            if info.st_dev != device or depth >= 256:
                raise ValueError(f'工程内有其他挂载点或过深目录：{relative}')
            if getattr(info, 'st_flags', 0) & getattr(stat, 'SF_DATALESS', 0x40000000):
                raise ValueError(f'素材尚未下载到本机：{relative}')
            if stat.S_ISDIR(info.st_mode):
                with _opened(parent, name, DIRECTORY) as child:
                    if _signature(os.fstat(child)) != stamp:
                        raise ValueError(f'工程目录已变化：{relative}')
                    visit(child, relative, depth + 1)
            elif stat.S_ISREG(info.st_mode):
                records[relative] = Entry(stamp)
            elif stat.S_ISLNK(info.st_mode):
                target = os.readlink(name, dir_fd=parent)
                if _signature(os.stat(name, dir_fd=parent, follow_symlinks=False)) != stamp:
                    raise ValueError(f'工程链接已变化：{relative}')
                records[relative] = Entry(stamp, target)
            else:
                raise ValueError(f'工程包含无法归档的特殊文件：{relative}')
        if _signature(os.fstat(parent)) != before:
            raise ValueError(f'盘点时工程目录发生变化：{path}')

    visit(fd, Path('.'), 0)
    return records, skipped


def _manifest_digest(records, omitted):
    data = [(str(path), row.signature, row.link) for path, row in records.items()]
    return hashlib.sha256(json.dumps((data, omitted), ensure_ascii=True).encode()).hexdigest()


def _resolve(records, relative):
    """Resolve project links entirely within the captured tree, without following disk symlinks."""
    remaining = deque(relative.parts)
    current = Path('.')
    hops = 0
    while remaining:
        part = remaining.popleft()
        if part == '..':
            if current == Path('.'):
                raise ValueError(f'引用离开工程目录：{relative}')
            current = current.parent
            continue
        target = current / part
        row = records.get(target)
        if row is None:
            raise ValueError(f'引用指向缺失或已排除的内容：{relative}')
        if row.link:
            link = Path(row.link)
            hops += 1
            if link.is_absolute() or hops > 40:
                raise ValueError(f'引用包含绝对链接或循环链接：{relative}')
            remaining.extendleft(reversed(link.parts))
        else:
            if remaining and not stat.S_ISDIR(row.mode):
                raise ValueError(f'引用穿过普通文件：{relative}')
            current = target
    return current


def _identity(fd):
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino, str(os.fstatvfs(fd).f_fsid)]


def _require_distinct_volume(source, destination):
    if os.fstat(source).st_dev == os.fstat(destination).st_dev:
        raise ValueError('请选择另一个已挂载磁盘中的目录')


def _available(destination, name, needed):
    try:
        os.stat(name, dir_fd=destination, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise ValueError('目标位置已有同名工程，两个目录均已保留')
    volume = os.fstatvfs(destination)
    if volume.f_flag & getattr(os, 'ST_RDONLY', 1) or volume.f_bavail * volume.f_frsize < needed:
        raise ValueError('目标磁盘只读或剩余空间不足')


def _sync_directory(fd):
    try:
        os.fsync(fd)
    except OSError as error:
        # Some removable filesystems support file synchronization but not directory fsync.
        if error.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise


def preview(source, destination, omitted, cancel=None):
    with actions._directory(source) as src, actions._directory(destination) as dst:
        _require_distinct_volume(src, dst)
        records, skipped = _tree(src, source, omitted, cancel)
        links = [path for path, entry in records.items() if entry.link]
        for path in links:
            _resolve(records, path)
        files = sum(stat.S_ISREG(entry.mode) for entry in records.values())
        length = sum(entry.size for entry in records.values())
        _available(dst, source.name, length)
        return dict(preview_id=uuid.uuid4().hex, source=str(source), destination=str(destination),
                    archive=str(destination / source.name), source_id=_identity(src), destination_id=_identity(dst),
                    manifest=_manifest_digest(records, skipped), files=files, bytes=length, links=len(links),
                    omitted_count=len(skipped), omitted=skipped[:30])


def _digest_fd(fd, cancel):
    os.lseek(fd, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    while True:
        _cancelled(cancel)
        data = os.read(fd, BLOCK)
        if not data:
            return digest.hexdigest()
        digest.update(data)


def _copy_file(source, destination, path, entry, cancel):
    with _opened(source, path.name, FILE) as src, _opened(destination, path.name, os.O_RDWR | os.O_CREAT |
                                                         os.O_EXCL | os.O_NOFOLLOW) as dst:
        if _signature(os.fstat(src)) != entry.signature:
            raise ValueError(f'归档源文件已变化：{path}')
        digest = hashlib.sha256()
        while True:
            _cancelled(cancel)
            data = os.read(src, BLOCK)
            if not data:
                break
            digest.update(data)
            remaining = memoryview(data)
            while remaining:
                remaining = remaining[os.write(dst, remaining):]
        if _signature(os.fstat(src)) != entry.signature:
            raise ValueError(f'复制时源文件已变化：{path}')
        os.fchmod(dst, 0o600 | (entry.mode & 0o100))
        modified = entry.signature[4]
        os.utime(dst, ns=(modified, modified))
        os.fsync(dst)
        before = _signature(os.fstat(dst))
        if before[3] != entry.size or _digest_fd(dst, cancel) != digest.hexdigest() or _signature(os.fstat(dst)) != before:
            raise ValueError(f'副本内容校验失败：{path}')
        return Entry(before)


def _copy(src, dst, records, cancel):
    children = defaultdict(list)
    for path in records:
        if path != Path('.'):
            children[path.parent].append(path)
    verified = {}

    def visit(source, destination, folder):
        for path in children[folder]:
            _cancelled(cancel)
            entry = records[path]
            if stat.S_ISDIR(entry.mode):
                os.mkdir(path.name, 0o700, dir_fd=destination)
                with _opened(source, path.name, DIRECTORY) as child_src, _opened(destination, path.name, DIRECTORY) as child_dst:
                    if _signature(os.fstat(child_src)) != entry.signature:
                        raise ValueError(f'工程目录已变化：{path}')
                    visit(child_src, child_dst, path)
            elif entry.link:
                os.symlink(entry.link, path.name, dir_fd=destination)
                verified[path] = Entry(_signature(os.stat(path.name, dir_fd=destination, follow_symlinks=False)), entry.link)
            else:
                verified[path] = _copy_file(source, destination, path, entry, cancel)
        modified = records[folder].signature[4]
        os.utime(destination, ns=(modified, modified))
        _sync_directory(destination)
        verified[folder] = Entry(_signature(os.fstat(destination)))

    visit(src, dst, Path('.'))
    return verified


def _parser(path):
    if path.name == 'manifest.json' and path.parent.name == '.vite':
        return integrations.vite_outputs
    return {'.fcpxml': integrations.fcpxml_sources, '.otio': integrations.otio_sources}.get(path.suffix.casefold())


def _read_reference_file(path, expected):
    with actions._directory(path.parent) as parent, _opened(parent, path.name, FILE) as fd:
        if _signature(os.fstat(fd)) != expected.signature:
            raise ValueError('工程文件已变化')
        with os.fdopen(os.dup(fd), 'rb') as stream:
            data = _small(stream)
        if _signature(os.fstat(fd)) != expected.signature:
            raise ValueError('读取工程文件时文件发生变化')
        return data


def _references(root, records, cancel):
    count, warnings = 0, []
    for relative, entry in records.items():
        _cancelled(cancel)
        path = root / relative
        extension = path.suffix.casefold()
        if extension in OPAQUE:
            warnings.append(f'{relative} · 未解析此工程格式')
        parser = _parser(path)
        html = extension in ('.html', '.htm')
        git = path.name == '.git'
        if not (parser or html or git) or not stat.S_ISREG(entry.mode):
            continue
        try:
            data = _read_reference_file(path, entry)
            if parser:
                targets = [target for target, _ in parser(path, data)]
            elif git:
                directive = data.decode('utf-8').strip()
                if not directive.startswith('gitdir: '):
                    raise ValueError('无法识别 Git 工作树路径')
                targets = [Path(os.path.normpath(path.parent / directive[8:]))]
            else:
                html_doc = _HTML()
                html_doc.feed(data.decode('utf-8-sig'))
                html_doc.close()
                if html_doc.partial:
                    warnings.append(f'{relative} · 动态、样式或响应式引用未解析')
                targets = []
                base = urljoin(path.as_uri(), html_doc.base or '')
                for value, _ in html_doc.links:
                    if not value or value.startswith('#'):
                        continue
                    if any(token in value for token in ('${', '{{', '<%')):
                        warnings.append(f'{relative} · 动态引用未解析')
                        continue
                    url = urlsplit(urljoin(base, value))
                    if url.scheme != 'file':
                        continue
                    if url.netloc not in ('', 'localhost'):
                        raise ValueError('链接指向其他主机上的文件')
                    targets.append(Path(os.path.normpath(unquote(url.path))))
            for target in targets:
                if not actions._inside(target, root):
                    raise ValueError('指向工程外的文件或原安装位置')
                _resolve(records, target.relative_to(root))
                count += 1
        except (ValueError, OSError, RecursionError, ParseError) as error:
            raise ValueError(f'归档引用校验失败：{relative} · {error}') from error
    return count, sorted(set(warnings))


def _remove_stage(parent, name, identity):
    def remove(fd):
        for item in os.listdir(fd):
            info = os.stat(item, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                with _opened(fd, item, DIRECTORY) as child:
                    if os.fstat(child).st_dev != identity[0]:
                        raise OSError('临时目录包含其他卷')
                    remove(child)
                os.rmdir(item, dir_fd=fd)
            else:
                os.unlink(item, dir_fd=fd)

    try:
        with _opened(parent, name, DIRECTORY) as stage:
            if _identity(stage) == identity:
                remove(stage)
            else:
                return
        os.rmdir(name, dir_fd=parent)
    except OSError:
        # A disconnected volume may retain its private stage. Never remove a replacement path.
        pass


def archive(plan, omitted, *, cancel=None, precommit=nullcontext):
    source = Path(plan['source'])
    destination = Path(plan['destination'])
    _cancelled(cancel)
    with actions._directory(source) as src, actions._directory(destination) as dst:
        if _identity(src) != plan['source_id'] or _identity(dst) != plan['destination_id']:
            raise ValueError('工程或目标磁盘已变化，请重新预览')
        _require_distinct_volume(src, dst)
        _available(dst, source.name, plan['bytes'])
        records, skipped = _tree(src, source, omitted, cancel)
        if _manifest_digest(records, skipped) != plan['manifest']:
            raise ValueError('工程文件或排除范围已变化，请重新预览')
        name = '.lumen-archive-' + uuid.uuid4().hex
        os.mkdir(name, 0o700, dir_fd=dst)
        stage_id = None
        try:
            with _opened(dst, name, DIRECTORY) as stage:
                stage_id = _identity(stage)
                verified = _copy(src, stage, records, cancel)
                references, warnings = _references(destination / name, verified, cancel)
                with precommit(), actions._directory(destination) as current_dst, actions._directory(source) as current_src:
                    _cancelled(cancel)
                    if _identity(current_dst) != plan['destination_id'] or _identity(current_src) != plan['source_id']:
                        raise ValueError('工程或目标磁盘已变化，请重新预览')
                    if _tree(current_src, source, omitted, cancel) != (records, skipped):
                        raise ValueError('校验期间原工程发生变化，请重新预览')
                    with _opened(current_dst, name, DIRECTORY) as current_stage:
                        if _identity(current_stage) != stage_id or _tree(current_stage, destination / name, (), cancel)[0] != verified:
                            raise ValueError('归档副本在校验后发生变化')
                    actions._rename(current_dst, name, current_dst, source.name, sync=False)
                    _sync_directory(current_dst)
        finally:
            if stage_id is not None:
                _remove_stage(dst, name, stage_id)
    return dict(status='verified', archive=str(destination / source.name), files=plan['files'], bytes=plan['bytes'],
                links=plan['links'], references=references, omitted=plan['omitted'], omitted_count=plan['omitted_count'],
                warnings=warnings[:30], warning_count=len(warnings))
