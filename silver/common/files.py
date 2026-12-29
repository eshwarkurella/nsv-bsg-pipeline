"""
Every file the silver layer reads or writes goes through here.

A path that starts with 'mem:/' is kept in memory (the S3 runner run_silver_s3.py: nothing is saved on the machine);
any other path is a normal file on disk (runs on a local folder, tests).
"""
import glob as _glob
import io
import os
import re

PREFIX = 'mem:/'
STORE = {}                       # 'mem:/silver/Zone=A/.../run.log' -> bytes

MAIN_ROAD = re.compile(r'(?<![a-z0-9])mcw(?![a-z0-9])')
SERVICE_ROAD = re.compile(r'(?<![a-z0-9])sr(?![a-z0-9])|service[ _-]*road')


def main_carriageway(names):
    """D2 delivered twice, main carriageway (MCW) and service road (SR): the MCW files of names; no file marked MCW:
       all but the SR ones; only SR files: all of them. Order kept."""
    low = [(n, str(n).replace('\\', '/').rsplit('/', 1)[-1].lower()) for n in names]
    return ([n for n, x in low if MAIN_ROAD.search(x)] or [n for n, x in low if not SERVICE_ROAD.search(x)]
            or list(names))


def in_memory(path):
    return str(path).replace('\\', '/').startswith(PREFIX)


def _key(path):
    return PREFIX + '/'.join(p for p in str(path).replace('\\', '/')[len(PREFIX):].split('/') if p)


def names(folder):
    """Every file below an in-memory folder, as paths relative to it."""
    start = _key(folder) + '/'
    return sorted(k[len(start):] for k in STORE if k.startswith(start))


def isdir(path):
    return bool(names(path)) if in_memory(path) else os.path.isdir(path)


def exists(path):
    return _key(path) in STORE or isdir(path) if in_memory(path) else os.path.exists(path)


def listdir(path):
    return sorted({n.split('/')[0] for n in names(path)}) if in_memory(path) else os.listdir(path)


def makedirs(path):
    if not in_memory(path):                      # in memory a folder is only a part of the name
        os.makedirs(path, exist_ok=True)


def find(root, folder, name):
    """Every <root>/**/<folder>/<name>."""
    if in_memory(root):
        return [os.path.join(root, n) for n in names(root) if f'/{n}'.endswith(f'/{folder}/{name}')]
    return _glob.glob(os.path.join(root, '**', folder, name), recursive=True)


def source(path):
    """What pandas / pyarrow read: the path itself, or the bytes of an in-memory file."""
    if not in_memory(path):
        return path
    if _key(path) not in STORE:
        raise FileNotFoundError(f"No such file: {path}")
    return io.BytesIO(STORE[_key(path)])


class _MemoryFile(io.BytesIO):
    """Kept in STORE when it is closed."""

    def __init__(self, key):
        super().__init__()
        self.key = key

    def close(self):
        if not self.closed:
            STORE[self.key] = self.getvalue()
        super().close()


def open_text(path, mode='r'):
    """open(path, mode, encoding='utf-8')"""
    if not in_memory(path):
        return open(path, mode, encoding='utf-8')
    return io.TextIOWrapper(source(path) if mode == 'r' else _MemoryFile(_key(path)), encoding='utf-8')


def save(path, write):
    """write(target) writes the file: target is the path itself, or a buffer that is then kept in memory."""
    if not in_memory(path):
        return write(path)
    buffer = io.BytesIO()
    write(buffer)
    STORE[_key(path)] = buffer.getvalue()


def save_csv(df, path, **options):
    save(path, lambda target: df.to_csv(target, index=False, **options))
