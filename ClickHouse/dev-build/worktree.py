# Local worktree helpers (per-step exec.py-path of resurrectool.yaml; private helpers are prefixed _wt_).
#
#   clangd_repack()   copy a source checkout's clangd background index (CLANGD_INDEX_SOURCE, default: the
#                     main worktree) into CLANGD_DIR, re-rooting every path: clangd keeps the shards whose
#                     file contents are unchanged and re-indexes only what differs.
#
# No version checks: a shard clangd can't read (another format) it simply re-indexes, and a shard this
# script can't parse is left out, with the same effect. After a clangd upgrade the master re-indexes
# first in the editor, and the next repack carries the new format over.
#
# Shard layout (clangd 21/22, format v20): <root>/.cache/clangd/index/<basename>.<xxh3_64(abs path), LE hex>.idx,
# a RIFF "CdIx" with chunks meta/stri/symb/refs/rela/srcs/cmdl. Every path lives in `stri` (u32 raw size +
# zlib of NUL-separated strings); other chunks refer to strings by index, so a rewrite that keeps the string
# order keeps the shard valid. clangd re-validates each file by its content digest only (Background.cpp
# shardIsStale), never by path or command.
#
# resurrectool constraint: only top-level imports and defs, and no column-0 lines inside bodies.
# Resolved vars arrive as globals.

import os
import re
import shutil
import struct
import subprocess
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, unquote


# ----------------------------------------------------------------------------- basics

def _wt_v(name, default=''):
    value = globals().get(name)
    return default if value is None or value == '' else str(value)


def _wt_say(text=''):
    print(text, flush=True)


def _wt_target():
    return Path(_wt_v('CLANGD_DIR') or os.getcwd()).resolve()


def _wt_index_dir(root):
    return Path(root) / '.cache' / 'clangd' / 'index'


def _wt_main_worktree(root):
    out = subprocess.run(['git', '-C', str(root), 'worktree', 'list', '--porcelain'],
                         capture_output=True, text=True, check=True).stdout
    return Path(out.splitlines()[0].split(' ', 1)[1]).resolve()


# ----------------------------------------------------------------------------- shard format

def _wt_read_shard(blob):
    if blob[:4] != b'RIFF' or blob[8:12] != b'CdIx':
        raise ValueError('not a clangd shard')
    chunks, i = [], 12
    while i < len(blob):
        cid, n = blob[i:i + 4], struct.unpack('<I', blob[i + 4:i + 8])[0]
        chunks.append([cid, blob[i + 8:i + 8 + n]])
        i += 8 + n + (n & 1)
    return chunks


def _wt_write_shard(chunks):
    body = b'CdIx'
    for cid, data in chunks:
        body += cid + struct.pack('<I', len(data)) + data + (b'\0' if len(data) & 1 else b'')
    return b'RIFF' + struct.pack('<I', len(body)) + body


def _wt_strings(stri):
    size = struct.unpack('<I', stri[:4])[0]
    raw = zlib.decompress(stri[4:]) if size else stri[4:]
    if size and len(raw) != size:
        raise ValueError('string table size mismatch')
    return raw.split(b'\0')      # the last element is the empty tail after the final NUL


def _wt_pack_strings(strs):
    raw = b'\0'.join(strs)
    return struct.pack('<I', len(raw)) + zlib.compress(raw)


def _wt_shard_name(path):
    import xxhash
    h = xxhash.xxh3_64_intdigest(path.encode())
    return f'{os.path.basename(path)}.{h.to_bytes(8, "little").hex().upper()}.idx'


def _wt_shard_names(index):
    # only finished shards: a live clangd leaves <name>.idx.temp-stream-* files that come and go
    return [n for n in os.listdir(index) if n.endswith('.idx')]


# ----------------------------------------------------------------------------- repack

def _wt_rewriter(src, dst):
    pairs = {src: dst, quote(src): quote(dst)}   # raw paths (flags, dirs) and file:// URIs
    # only at a path boundary: <master> must not match <master>-<slug>
    pats = [(re.compile(re.escape(a.encode()) + rb'(?=[/=:,;\s"\']|$)'), b.encode()) for a, b in pairs.items()]

    def rewrite(s):
        for pat, repl in pats:
            s = pat.sub(repl, s)
        return s
    return rewrite


def _wt_repack_one(name, src_index, out_index, src, dst, rewrite):
    try:
        blob = (src_index / name).read_bytes()
    except FileNotFoundError:   # replaced by a live clangd between listdir and read (it renames atomically)
        return 'vanished'
    try:
        chunks = _wt_read_shard(blob)
        stri = next(c for c in chunks if c[0] == b'stri')
        strs = _wt_strings(stri[1])
    except (ValueError, StopIteration, struct.error, zlib.error):
        return 'skipped'        # a layout this script doesn't know: left out, clangd re-indexes that file
    # the shard's own file: the URI whose basename + path hash give this file name
    own = None
    for s in strs:
        if s.startswith(b'file://'):
            path = unquote(s[7:].decode())
            if _wt_shard_name(path) == name:
                own = path
                break
    stri[1] = _wt_pack_strings([rewrite(s) for s in strs])
    new_name = name
    if own and (own == src or own.startswith(src + '/')):
        new_name = _wt_shard_name(dst + own[len(src):])
    (out_index / new_name).write_bytes(_wt_write_shard(chunks))
    return 'moved' if new_name != name else ('kept' if own else 'unmatched')


def clangd_repack():
    dst = _wt_target()
    src = Path(_wt_v('CLANGD_INDEX_SOURCE') or _wt_main_worktree(dst)).resolve()
    if src == dst:
        raise RuntimeError(f'{dst} is the index source itself')
    src_index, dst_index = _wt_index_dir(src), _wt_index_dir(dst)
    if not src_index.is_dir():
        raise RuntimeError(f'{src_index} is missing: open {src} in the editor first, clangd indexes it there')
    tmp = dst_index.with_name('index.rsrctl-tmp')
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    rewrite = _wt_rewriter(str(src), str(dst))
    names = _wt_shard_names(src_index)
    t0 = time.time()
    with ThreadPoolExecutor(os.cpu_count()) as ex:
        res = list(ex.map(lambda n: _wt_repack_one(n, src_index, tmp, str(src), str(dst), rewrite), names))
    if dst_index.exists():
        shutil.rmtree(dst_index)
    tmp.rename(dst_index)
    counts = {k: res.count(k) for k in ('moved', 'kept', 'unmatched', 'vanished', 'skipped')}
    _wt_say(f'clangd repack: {len(names)} shards {src} -> {dst} in {time.time() - t0:.1f}s {counts}')


def clangd_repack_ok():
    """Done once: the worktree already has an index (repacked or its own)."""
    if _wt_v('CLANGD_REPACK_FORCE') in ('1', 'true', 'yes'):
        return False
    d = _wt_index_dir(_wt_target())
    return d.is_dir() and any(n.endswith('.idx') for n in os.listdir(d))
