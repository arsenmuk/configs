# Remote project dir helpers (file-global exec.py-path of resurrectool.yaml, composed with run.py into one module: private helpers are prefixed _repo_).
#
# L = the local checkout (--workdir): any git checkout (main clone, linked worktree, plain clone);
#     its topology is irrelevant. Only HEAD, origin, the delta vs base B and submodule pins matter.
# D = the remote project dir (RSRCTL_REMOTE_WORKDIR, by default the same path as L), seen inside the
#     container. D missing: created with `git clone --local` from REMOTE_MASTERDIR when set (a big clone
#     on the target: cloned from L's origin by remote-master-checkout if missing, otherwise only read),
#     else cloned from L's origin. D present: only verified and synced. Submodules are real git
#     submodules (.git/modules, as in any checkout); with REMOTE_MASTERDIR a missing store is first
#     copied from the master's with objects/ hardlinked, so `submodule update` fetches only what it lacks.
# B = the newest origin-reachable commit closest to L's HEAD (_base).
#
# Steps converge D BY CONTENT: a file is written only if its content must change, so two identical
# raises write nothing and ninja rebuilds exactly what changed. (A base move is a plain `checkout -f`:
# git rewrites only files that differ between the two commits, plus D's dirty files, i.e. the local
# delta that sync then copies back.)
#   remote-master-checkout  REMOTE_MASTERDIR (if set) is a clone of L's origin (clone it with submodules)
#   remote-dir    D exists, is a repo root with L's origin           (clone --local from REMOTE_MASTERDIR, else from origin)
#   remote-reset  no stale locks / interrupted ops / broken index / root-owned git files (metadata only)
#   merge-base    HEAD == B on L's branch                             (checkout -f: git drops files that left the tree)
#   sync          D's dirty set == L's delta vs B, by content         (copy / delete / restore paths)
#   submodules    D's submodules at L's commits                       (git submodule update --init --force, then git clean)
#   presets, compile-commands      (configure / build: run.py)
#
# Invariant that keeps resurrectool's upfront checks valid: every *_ok() compares ITS part of D with the
# desired state computed from L (preconditions included, e.g. sync needs HEAD == B) and returns False
# when D is missing or not ready; no step touches a part owned by a later step or replaces D wholesale.
# A stale check can then only say "fix" where nothing is left to do (the fix re-assesses and is a no-op).
#
# resurrectool constraint: only top-level imports and defs, and no column-0 lines inside bodies
# (shell/python templates are indented and dedented). Resolved vars arrive as globals.

import fcntl
import hashlib
import json
import os
import shlex
import subprocess
import tempfile
import textwrap
from pathlib import Path
from urllib.parse import urlparse


# ----------------------------------------------------------------------------- basics

def _repo_v(name, default=''):
    value = globals().get(name)
    return default if value is None or value == '' else str(value)


def _repo_flag(name):
    return _repo_v(name).lower() in ('1', 'true', 'yes', 'y')


def _repo_say(text=''):
    print(text, flush=True)


def _repo_dd(text):
    return textwrap.dedent(text).strip('\n') + '\n'


def _repo_q(s):
    return shlex.quote(str(s))


def _repo_jobs():
    return int(_repo_v('SUBMODULE_PARALLEL_JOBS', '16'))


def _repo_run(argv, *, cwd=None, data=None, check=True, capture=True, show=False, timeout=None):
    argv = [str(a) for a in argv]
    if show:
        _repo_say('$ ' + shlex.join(argv))
    p = subprocess.run(argv, cwd=cwd, input=data, timeout=timeout,
                       stdout=subprocess.PIPE if capture else None,
                       stderr=subprocess.PIPE if capture else None)
    if check and p.returncode:
        err = (p.stderr or b'').decode(errors='replace').strip()[-3000:]
        raise RuntimeError(f'command failed (exit {p.returncode}): {shlex.join(argv)}'
                           + (f'\n{err}' if err else ''))
    return p


def _repo_git(repo, *args, check=True):
    # rstrip only: leading spaces are significant (e.g. `git submodule status` flags)
    return _repo_run(['git', '-C', repo, *args], check=check).stdout.decode(errors='replace').rstrip()


def _repo_ident(url):
    """Origin identity: the GitHub ssh and https spellings of one repo compare equal."""
    url = (url or '').strip().removesuffix('/').removesuffix('.git')
    if url.startswith('git@github.com:'):
        return url.split(':', 1)[1].lower()
    parsed = urlparse(url)
    return parsed.path.strip('/').lower() if parsed.hostname == 'github.com' else url


def _repo_kv(text):
    out = {}
    for line in text.splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            out[k.strip()] = v.strip()
    return out


def _repo_blob(path):
    """[git blob id, exec bit] of a file or symlink; None if absent; 'dir' for a directory.
    Keep identical to blob() in _repo_agent_src(): both sides must hash the same way."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if os.path.islink(path):
        data = os.fsencode(os.readlink(path))
        return [hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest(), 0]
    if os.path.isdir(path):
        return 'dir'
    h = hashlib.sha1(b'blob %d\0' % st.st_size)
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return [h.hexdigest(), 1 if st.st_mode & 0o100 else 0]


# ----------------------------------------------------------------------------- transport

def _repo_ssh_opts():
    return ['-o', 'ServerAliveInterval=60', '-o', 'BatchMode=yes', '-o', 'ControlMaster=auto',
            '-o', 'ControlPersist=120', '-o', 'ControlPath=/tmp/rsrctl-ssh-%C']


def _repo_is_remote():
    """ssh / ssh-docker targets. docker-local shares the local tree and behaves like local."""
    return bool(_repo_v('RSRCTL_HOST'))


def _repo_wrap(inner, *, root=False, auth=False, lock=None):
    """argv running `inner` on the target (container on the ssh host). auth=True delivers
    GITHUB_TOKEN by NAME (the value only via the inherited env or stdin, see _repo_stdin), mirroring
    resurrectool's own secret delivery. lock= runs `inner` under flock."""
    host, container, user = _repo_v('RSRCTL_HOST'), _repo_v('RSRCTL_CONTAINER'), _repo_v('RSRCTL_CONTAINER_USER')
    argv = list(inner)
    if lock:
        argv = ['flock', lock, *argv]
    if container:
        who = ['-u', 'root'] if root else (['-u', user] if user else [])
        env = ['-e', 'GITHUB_TOKEN'] if auth else []
        argv = ['docker', 'exec', '-i', *who, *env, container, *argv]
    if host:
        remote = shlex.join(argv)
        if auth:
            remote = 'IFS= read -r GITHUB_TOKEN; export GITHUB_TOKEN; ' + remote
        argv = ['ssh', *_repo_ssh_opts(), host, remote]
    return argv


def _repo_token():
    token = os.environ.get('GITHUB_TOKEN', '')
    if not token:
        raise RuntimeError('GITHUB_TOKEN is not set in the local environment '
                           '(declared as a secret of resurrectool.yaml)')
    return token


def _repo_stdin(script, auth):
    """stdin for _repo_wrap: over ssh the token travels as the first line, never in argv or on disk."""
    if auth and _repo_v('RSRCTL_HOST'):
        return (_repo_token() + '\n' + script).encode()
    return script.encode()


def _repo_auth_preamble():
    """Git over https with the token from the environment: rewrites ssh origins at runtime only
    (nothing is written to .git/config) and never puts the token into a URL or argv."""
    helper = '!f() { test "$1" = get && echo username=x-access-token && echo "password=$GITHUB_TOKEN"; }; f'
    return _repo_dd(f'''
        export GH_TOKEN="$GITHUB_TOKEN" GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=4
        export GIT_CONFIG_KEY_0=url.https://github.com/.insteadOf GIT_CONFIG_VALUE_0=git@github.com:
        export GIT_CONFIG_KEY_1=url.https://github.com/.insteadOf GIT_CONFIG_VALUE_1=ssh://git@github.com/
        export GIT_CONFIG_KEY_2=credential.https://github.com.helper GIT_CONFIG_VALUE_2=
        export GIT_CONFIG_KEY_3=credential.https://github.com.helper GIT_CONFIG_VALUE_3={_repo_q(helper)}
        ''')


def _repo_where(root=False):
    host, container = _repo_v('RSRCTL_HOST'), _repo_v('RSRCTL_CONTAINER')
    parts = [host or 'local']
    if container:
        parts.append(container + (' as root' if root else ''))
    return ' :: '.join(parts)


def _repo_sh_rc(script, *, root=False, show=True, timeout=None, auth=False, lock=None):
    """Run a POSIX sh script on the target; returns (rc, stdout+stderr)."""
    if auth:
        _repo_token()
        script = _repo_auth_preamble() + script
    if show:
        tags = (' +GITHUB_TOKEN' if auth else '') + (f' flock {lock}' if lock else '')
        _repo_say(f"$ [{_repo_where(root)}{tags}] sh <<'EOF'\n{script.rstrip()}\nEOF")
    p = _repo_run(_repo_wrap(['sh', '-s'], root=root, auth=auth, lock=lock), data=_repo_stdin(script, auth),
             check=False, timeout=timeout)
    text = (p.stdout + p.stderr).decode(errors='replace')
    if show and text.strip():
        _repo_say(textwrap.indent(text.rstrip(), '  '))
    return p.returncode, text


def _repo_sh(script, **kw):
    rc, text = _repo_sh_rc(script, **kw)
    if rc:
        raise RuntimeError(f'script failed (exit {rc}) on {_repo_where(kw.get("root", False))}:\n'
                           + text.strip()[-3000:])
    return text


def _repo_stream(script, timeout=None):
    """Run a script on the target with live output; returns the exit code."""
    _repo_say(f"$ [{_repo_where()}] sh <<'EOF'\n{script.rstrip()}\nEOF")
    return _repo_run(_repo_wrap(['sh', '-s']), data=script.encode(), check=False, capture=False,
                timeout=timeout).returncode


# ----------------------------------------------------------------------------- remote agent

def _repo_agent_src():
    """Python run inside the container, one command per call: main(cmd, args) prints
    '@@json <result>'. Progress lines go to stdout as plain text."""
    return _repo_dd('''
        import errno, hashlib, json, os, shutil, subprocess, sys

        STATES = ['rebase-merge', 'rebase-apply', 'MERGE_HEAD', 'MERGE_MSG', 'MERGE_MODE', 'AUTO_MERGE',
                  'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'sequencer', 'BISECT_LOG', 'BISECT_START',
                  'BISECT_TERMS', 'BISECT_NAMES', 'BISECT_EXPECTED_REV']

        def run(*argv, cwd=None, inp=None, env=None):
            return subprocess.run([str(a) for a in argv], cwd=cwd, input=inp, env=env, capture_output=True)

        def out(*argv, cwd=None):
            p = run(*argv, cwd=cwd)
            return p.stdout.decode(errors='replace').strip() if p.returncode == 0 else None

        def err(p):
            return (p.stderr or b'').decode(errors='replace').strip()[-1500:]

        def blob(path):
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                return None
            if os.path.islink(path):
                data = os.fsencode(os.readlink(path))
                return [hashlib.sha1(b'blob %d\\0' % len(data) + data).hexdigest(), 0]
            if os.path.isdir(path):
                return 'dir'
            h = hashlib.sha1(b'blob %d\\0' % st.st_size)
            with open(path, 'rb') as f:
                for chunk in iter(lambda: f.read(1 << 20), b''):
                    h.update(chunk)
            return [h.hexdigest(), 1 if st.st_mode & 0o100 else 0]

        def rm(path):
            if os.path.islink(path) or os.path.isfile(path):
                os.unlink(path)
            elif os.path.isdir(path):
                shutil.rmtree(path)

        def is_perm(exc):
            return isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EPERM)

        def free_path(root, rel):
            """Make root/rel writable as a file: drop non-directory parents and a directory at rel."""
            parts = rel.split('/')
            for i in range(1, len(parts)):
                p = os.path.join(root, *parts[:i])
                if os.path.lexists(p) and (os.path.islink(p) or not os.path.isdir(p)):
                    os.unlink(p)
            p = os.path.join(root, rel)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)

        def prune_empty(root, rel):
            parts = rel.split('/')[:-1]
            while parts:
                p = os.path.join(root, *parts)
                try:
                    os.rmdir(p)
                except OSError:
                    return
                parts.pop()

        def gitdir(d):
            return out('git', '-C', d, 'rev-parse', '--absolute-git-dir')

        # ---- probe / reset

        def walk_gitdir(gd):
            locks, foreign, uid = [], [], os.getuid()
            for root, dirs, files in os.walk(gd):
                for name in dirs + files:
                    p = os.path.join(root, name)
                    try:
                        if os.lstat(p).st_uid != uid:
                            foreign.append(p)
                    except OSError:
                        pass
                if os.path.basename(root) == 'objects':
                    dirs[:] = [x for x in dirs if x in ('info', 'pack')]
                locks += [os.path.join(root, f) for f in files
                          if f.endswith('.lock') and not f.startswith('rsrctl')]
            return locks, foreign

        def cmd_probe(a):
            d = a['d']
            r = {'exists': os.path.lexists(d)}
            if not r['exists']:
                return r
            top = out('git', '-C', d, 'rev-parse', '--show-toplevel')
            r['is_repo'] = bool(top) and os.path.realpath(top) == os.path.realpath(d)
            if not r['is_repo']:
                return r
            gd = gitdir(d)
            r['origin'] = out('git', '-C', d, 'remote', 'get-url', 'origin') or ''
            r['head'] = out('git', '-C', d, 'rev-parse', '-q', '--verify', 'HEAD') or ''
            r['branch'] = out('git', '-C', d, 'symbolic-ref', '-q', '--short', 'HEAD') or ''
            r['checked_out'] = bool(run('git', '-C', d, 'ls-files').stdout[:1])
            r['dev'] = os.stat(d).st_dev
            if a.get('health'):
                locks, foreign = walk_gitdir(gd)
                r['locks'] = locks[:50]
                r['foreign'] = len(foreign)
                r['inprogress'] = [s for s in STATES if os.path.lexists(os.path.join(gd, s))]
                r['index_ok'] = run('git', '-C', d, 'ls-files', '-s').returncode == 0
            return r

        def cmd_reset(a):
            d = a['d']
            gd = gitdir(d)
            locks, _ = walk_gitdir(gd)
            if locks:
                if run('pgrep', '-x', 'git').returncode == 0:
                    raise SystemExit('a git process is running in this container; not touching ' + ', '.join(locks[:5]))
                for p in locks:
                    print('removing stale ' + p)
                    os.unlink(p)
            for s in STATES:
                p = os.path.join(gd, s)
                if os.path.lexists(p):
                    print('removing interrupted-operation state ' + p)
                    rm(p)
            if run('git', '-C', d, 'ls-files', '-s').returncode:
                print('index unreadable: rebuilding it from HEAD (files untouched)')
                os.unlink(os.path.join(gd, 'index'))
                p = run('git', '-C', d, 'reset', '-q')
                if p.returncode:
                    raise SystemExit('git reset failed: ' + err(p))
            if a.get('deep'):
                keep = ['-e', '!/build', '-e', '!/ci/tmp', '-e', '!/CMakePresets.json', '-e', '!/compile_commands.json']
                p = run('git', '-C', d, 'clean', '-ffdX', *keep)
                print(p.stdout.decode(errors='replace').strip() or 'deep clean: nothing to remove')
            return {}

        # ---- sync

        def cmd_status(a):
            d = a['d']
            p = run('git', '-C', d, 'status', '--porcelain=v1', '-z', '-uall', '--ignore-submodules=all', '--no-renames')
            if p.returncode:
                raise SystemExit('git status failed: ' + err(p))
            res = {}
            for rec in p.stdout.split(b'\\0'):
                if len(rec) < 4:
                    continue
                xy, path = rec[:2].decode(), os.fsdecode(rec[3:])
                tracked = xy != '??'
                path = path.rstrip('/')
                full = os.path.join(d, path)
                res[path] = {'v': blob(full), 'tracked': tracked}
            return res

        def cmd_sync_apply(a):
            d, base = a['d'], a['base']
            perm, done = [], {'freed': 0, 'deleted': 0, 'removed': 0, 'restored': 0}
            for rel in a['copy']:
                try:
                    free_path(d, rel)
                    done['freed'] += 1
                except OSError as exc:
                    if not is_perm(exc):
                        raise
                    perm.append(rel)
            for key, rels in (('deleted', a['delete']), ('removed', a['remove'])):
                for rel in rels:
                    try:
                        rm(os.path.join(d, rel))
                        prune_empty(d, rel)
                        done[key] += 1
                    except OSError as exc:
                        if not is_perm(exc):
                            raise
                        perm.append(rel)
            if a['restore']:
                try:
                    for rel in a['restore']:
                        free_path(d, rel)
                except OSError as exc:
                    if not is_perm(exc):
                        raise
                    perm += a['restore']
                spec = b'\\0'.join(os.fsencode(p) for p in a['restore']) + b'\\0'
                p = run('git', '-C', d, '--literal-pathspecs', 'checkout', base, '--pathspec-from-file=-',
                        '--pathspec-file-nul', inp=spec)
                if p.returncode:
                    if 'ermission denied' in err(p) or 'not permitted' in err(p):
                        perm += a['restore']
                    else:
                        raise SystemExit('git checkout of restored paths failed: ' + err(p))
                else:
                    done['restored'] = len(a['restore'])
            return {'perm': sorted(set(perm)), 'done': done}

        # ---- submodules: plain git (`git submodule update`), nothing of our own in .git

        LEGACY = ['rsrctl-modules', 'rsrctl-submodules.json']   # the old scheme: own stores + placed trees

        def sub_status(d):
            """{path: (flag, sha)} of `git submodule status --recursive`: flag ' ' at the pin,
            '+' at another commit (sha = its HEAD), '-' not initialized, 'U' conflict."""
            p = run('git', '-C', d, 'submodule', 'status', '--recursive')
            if p.returncode:
                raise SystemExit('git submodule status failed: ' + err(p))
            res = {}
            for line in p.stdout.decode(errors='replace').splitlines():
                parts = line[1:].split()
                if len(line) > 42 and line[0] in ' +-U' and len(parts) >= 2:
                    res[parts[1]] = (line[0], parts[0])
            return res

        def cmd_submodules_ok(a):
            d, desired = a['d'], a['desired']
            have = sub_status(d)
            bad = {}
            for path, sha in desired.items():
                flag, cur = have.get(path, ('-', ''))
                if flag not in ' +' or cur != sha:
                    bad[path] = f'{"not initialized" if flag == "-" else "at " + cur[:10]}, want {sha[:10]}'
            gd = gitdir(d)
            left = [x for x in LEGACY if os.path.lexists(os.path.join(gd, x))]
            if left:
                bad['.git'] = 'old placed-submodule state: ' + ', '.join(left)
            return {'bad': bad}

        def module_names(d):
            """{path: name} from the superproject's .gitmodules (git keeps stores by name)."""
            p = run('git', '-C', d, 'config', '-f', '.gitmodules', '--get-regexp', '^submodule[.].*[.]path$')
            res = {}
            for line in p.stdout.decode(errors='replace').splitlines():
                key, _, path = line.partition(' ')
                res[path] = key[len('submodule.'):-len('.path')]
            return res

        def seed(src, dst):
            """dst = a copy of the store src with objects/ hardlinked: git never rewrites an object or a
            pack in place, so sharing them is safe; every other file (config, refs, logs, index) is copied."""
            tmp = dst + '.rsrctl-tmp'
            rm(tmp)
            try:
                for root, dirs, files in os.walk(src):
                    rel = os.path.relpath(root, src)
                    os.makedirs(os.path.join(tmp, rel), exist_ok=True)
                    shared = 'objects' in rel.split(os.sep)
                    for f in files:
                        s, t = os.path.join(root, f), os.path.join(tmp, rel, f)
                        if os.path.islink(s):
                            os.symlink(os.readlink(s), t)
                        elif shared:
                            os.link(s, t)
                        else:
                            shutil.copy2(s, t)
                run('git', '--git-dir', tmp, 'config', 'gc.auto', '0')   # a repack would unshare the packs
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.rename(tmp, dst)
                return True
            except OSError as exc:
                rm(tmp)
                print(f'not seeding {dst} from {src} ({exc}): git fetches it instead')
                return False

        def cmd_submodules(a):
            d, m, jobs = a['d'], a['m'], str(a['jobs'])
            gd = gitdir(d)
            for x in LEGACY:
                if os.path.lexists(os.path.join(gd, x)):
                    print(f'removing the old placed-submodule state .git/{x}')
                    rm(os.path.join(gd, x))
            have = sub_status(d)
            # a submodule dir with files but no .git is nothing git knows (e.g. a tree placed by the old
            # scheme): `update --init` refuses a non-empty dir, so clear it
            stale = [p for p in sorted(have) if have[p][0] == '-' and os.path.isdir(os.path.join(d, p))
                     and os.listdir(os.path.join(d, p)) and not os.path.lexists(os.path.join(d, p, '.git'))]
            for p in stale:
                rm(os.path.join(d, p))
            if stale:
                print(f'cleared {len(stale)} submodule dir(s) git does not know (no .git): {", ".join(stale[:5])}'
                      + (' ...' if len(stale) > 5 else ''))
            if m:
                mgd, seeded = gitdir(m), 0
                for path, name in module_names(d).items():
                    src, dst = os.path.join(mgd, 'modules', name), os.path.join(gd, 'modules', name)
                    if os.path.isdir(src) and not os.path.exists(dst):
                        seeded += seed(src, dst)
                if seeded:
                    print(f'seeded {seeded} submodule store(s) from {m} (objects hardlinked)')

            def git_ok(*args, cwd=d):
                p = run('git', *args, cwd=cwd)
                text = (p.stdout + p.stderr).decode(errors='replace').strip()
                if text:
                    print(text)
                return p.returncode == 0, text

            steps = [('submodule', 'sync', '-q', '--recursive'),
                     # stat cache first: `update --force` re-checks-out, and rewrites stat-stale files
                     ('submodule', 'foreach', '-q', '--recursive', 'git update-index -q --refresh >/dev/null || true'),
                     ('submodule', 'update', '--init', '--recursive', '--force', '-j', jobs)]
            for args in steps:
                ok, text = git_ok(*args)
                if not ok:
                    return {'perm': 'ermission denied' in text, 'error': text[-1500:]}
            # L's checked-out commit where it differs from the pin (a bump not committed yet)
            have = sub_status(d)
            for path in sorted(a['desired'], key=lambda p: p.count('/')):
                sha, sub = a['desired'][path], os.path.join(d, path)
                if have.get(path, ('', ''))[1] == sha:
                    continue
                print(f'{path}: checking out {sha[:12]} (local, not the pin)')
                if run('git', '-C', sub, 'cat-file', '-e', sha + '^{commit}').returncode:
                    git_ok('-C', sub, 'fetch', '-q', '--no-tags', 'origin', sha)
                for args in (('checkout', '-q', '-f', '--detach', sha),
                             ('submodule', 'update', '--init', '--recursive', '--force')):
                    ok, text = git_ok('-C', sub, *args)
                    if not ok:
                        return {'perm': 'ermission denied' in text, 'error': f'{path}: {text[-1500:]}'}
            # what is left from the previous pins / runs: untracked files (ignored ones too with DEEP_CLEAN)
            ok, text = git_ok('submodule', 'foreach', '-q', '--recursive',
                              'git clean -ffdxq' if a.get('deep') else 'git clean -ffdq')
            if not ok:
                return {'perm': 'ermission denied' in text, 'error': text[-1500:]}
            return {'perm': False, 'error': ''}

        def main(cmd, args):
            res = globals()['cmd_' + cmd](args)
            print('@@json ' + json.dumps(res), flush=True)
        ''')


def _repo_agent(cmd, args, *, root=False, auth=False, lock=None, timeout=3600, show=True):
    """Run one agent command on the target; returns its JSON result."""
    prog = _repo_agent_src() + f'main({cmd!r}, json.loads({json.dumps(args)!r}))\n'
    script = f"python3 - <<'RSRCTL_PY'\n{prog}RSRCTL_PY\n"
    rc, text = _repo_sh_rc(script, root=root, auth=auth, lock=lock, show=False, timeout=timeout)
    lines = text.splitlines()
    res = next((l for l in reversed(lines) if l.startswith('@@json ')), None)
    if show:
        for l in lines:
            if not l.startswith('@@json ') and l.strip():
                _repo_say('  ' + l)
    if rc or res is None:
        raise RuntimeError(f'agent {cmd} failed on {_repo_where(root)}:\n{text.strip()[-3000:]}')
    return json.loads(res[len('@@json '):])


def _repo_chown_paths(d, rels):
    """Give root-owned leftovers (container jobs) under the given repo-relative paths back to the
    owner of D, so the next write as the container user succeeds. Touches only these paths."""
    targets = sorted({os.path.join(d, r.rstrip('/')) for r in rels})
    if not targets:
        return
    _repo_say(f'### re-owning root-owned files under {len(targets)} path(s)')
    listing = ''.join(f'{_repo_q(t)}\n' for t in targets)
    _repo_sh(_repo_dd(f'''
        own=$(stat -c %u:%g {_repo_q(d)})
        while IFS= read -r t; do
          eval "set -- $t"
          p="$1"
          while [ ! -e "$p" ] && [ "$p" != {_repo_q(d)} ]; do p=$(dirname "$p"); done
          [ "$p" = {_repo_q(d)} ] && continue
          find "$p" ! -user "${{own%%:*}}" -print0 | xargs -0 -r chown -h "$own"
          a=$(dirname "$p")        # parents too: a root-owned dir blocks creating/removing entries
          while [ "$a" != {_repo_q(d)} ] && [ "$a" != / ]; do
            [ "$(stat -c %u "$a")" = "${{own%%:*}}" ] || chown -h "$own" "$a"
            a=$(dirname "$a")
          done
        done <<'RSRCTL_LIST'
        ''') + listing + 'RSRCTL_LIST\n', root=True, show=False, timeout=3600)


# ----------------------------------------------------------------------------- local truth

def _repo_base(src):
    """Newest origin-reachable commit to anchor D at: HEAD when fully pushed, otherwise the
    pushed boundary commit with the smallest diff to HEAD (fork point / last pushed commit)."""
    head = _repo_git(src, 'rev-parse', 'HEAD')
    if not _repo_git(src, 'for-each-ref', '--count=1', 'refs/remotes/origin'):
        raise RuntimeError(f'{src}: no refs/remotes/origin/* — run `git fetch origin` first')
    if not _repo_git(src, 'rev-list', '-n', '1', 'HEAD', '--not', '--remotes=origin'):
        return head
    bounds = [line[1:] for line in _repo_git(src, 'rev-list', '--boundary', 'HEAD', '--not',
                                         '--remotes=origin').splitlines() if line.startswith('-')]
    if not bounds:
        raise RuntimeError(f'{src}: HEAD shares no history with origin')

    def cost(sha):
        return len(_repo_git(src, 'diff', '--name-only', '--no-renames', sha, 'HEAD').splitlines())
    return min(bounds[:20], key=cost)


def _repo_local(_cache={}):
    if _cache:
        return _cache
    src = str(Path(_repo_v('RSRCTL_WORKDIR')).resolve())
    if _repo_git(src, 'rev-parse', '--show-toplevel', check=False) != src:
        raise RuntimeError(f'{src} is not the root of a git checkout')
    _cache.update({'src': src, 'head': _repo_git(src, 'rev-parse', 'HEAD'),
                   'branch': _repo_git(src, 'symbolic-ref', '-q', '--short', 'HEAD', check=False),
                   'origin': _repo_git(src, 'remote', 'get-url', 'origin'), 'base': _repo_base(src),
                   'origin_head': _repo_git(src, 'symbolic-ref', '-q', '--short', 'refs/remotes/origin/HEAD',
                                            check=False).removeprefix('origin/')})
    return _cache


def _repo_remote_dir():
    d = _repo_v('RSRCTL_REMOTE_WORKDIR').rstrip('/')
    if not d.startswith('/'):
        raise ValueError(f'RSRCTL_REMOTE_WORKDIR must be absolute, got {d!r}')
    return d


def _repo_master_dir():
    m = _repo_v('REMOTE_MASTERDIR').rstrip('/')
    if m and not m.startswith('/'):
        raise ValueError(f'REMOTE_MASTERDIR must be an absolute path inside the container, got {m!r}')
    return m


def _repo_lock(d):
    return f'{os.path.dirname(d)}/.{os.path.basename(d)}.rsrctl.lock'


def _repo_probe(d, health=False):
    return _repo_agent('probe', {'d': d, 'health': health}, show=False)


def _repo_same_repo(st, loc):
    return bool(st.get('exists') and st.get('is_repo') and _repo_ident(st.get('origin')) == _repo_ident(loc['origin']))


def _repo_local_lock(src):
    """Exclusive lock on one local checkout: the local and docker-local tracks share its tree."""
    fd = open(Path(_repo_git(src, 'rev-parse', '--path-format=absolute', '--git-dir')) / 'rsrctl.lock', 'a')
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


# ----------------------------------------------------------------------------- remote-master-checkout + remote-dir

def _repo_refuse_foreign(st, d, loc):
    """An existing dir that is not a clone of L's origin is never touched."""
    if st.get('exists') and not _repo_same_repo(st, loc):
        what = 'is not the root of a git repo' if not st.get('is_repo') else \
            f'has origin {st.get("origin")!r}, local {loc["origin"]!r}'
        raise RuntimeError(f'{_repo_where()}:{d} exists but {what}: fix or remove it by hand')


def _repo_create(d, clone, *, auth=False, timeout=3600):
    """Create d atomically: `clone` (shell lines, $T = the temp dir) fills d.rsrctl-tmp, then mv."""
    tmp = f'{d}.rsrctl-tmp'
    _repo_sh(_repo_dd(f'''
        set -e
        if [ -e {_repo_q(d)} ]; then echo "already created by a concurrent run"; exit 0; fi
        mkdir -p {_repo_q(os.path.dirname(d))}
        T={_repo_q(tmp)}
        rm -rf "$T"
        ''') + _repo_dd(clone) + f'mv "$T" {_repo_q(d)}\n', auth=auth, lock=_repo_lock(d), timeout=timeout)


def remote_master_ok():
    return _repo_same_repo(_repo_probe(_repo_master_dir()), _repo_local())


def remote_master_fix():
    """Clone REMOTE_MASTERDIR from L's origin with all submodules (only when REMOTE_MASTERDIR is set:
    the yaml skip-if guards it); an existing dir is never touched (read-only for this tool)."""
    loc, m = _repo_local(), _repo_master_dir()
    if not m:
        raise RuntimeError('REMOTE_MASTERDIR is not set')
    st = _repo_probe(m)
    if _repo_same_repo(st, loc):
        return
    _repo_refuse_foreign(st, m, loc)
    _repo_say(f'### cloning the master {m} from {loc["origin"]} (with submodules)')
    _repo_create(m, f'''
        git clone -q {_repo_q(loc["origin"])} "$T"
        git -C "$T" submodule update -q --init --recursive -j {_repo_jobs()}
        ''', auth=True, timeout=6 * 3600)
    if not remote_master_ok():
        raise RuntimeError(f'{m} still not a clone of {loc["origin"]} after cloning')


def remote_dir_ok():
    return _repo_same_repo(_repo_probe(_repo_remote_dir()), _repo_local())


def remote_dir_fix():
    """D missing: `git clone --local` from REMOTE_MASTERDIR when set (objects hardlinked), else a plain
    clone of L's origin; merge-base then checks the base out, submodules runs `git submodule update`."""
    loc, d = _repo_local(), _repo_remote_dir()
    st = _repo_probe(d)
    if _repo_same_repo(st, loc):
        return
    _repo_refuse_foreign(st, d, loc)
    m = _repo_master_dir()
    if not m:
        _repo_say(f'### creating {d}: cloning {loc["origin"]} (no REMOTE_MASTERDIR)')
        _repo_create(d, f'git clone -q {_repo_q(loc["origin"])} "$T"\n',
                     auth=True, timeout=3 * 3600)
    else:
        if m == d:
            raise RuntimeError(f'REMOTE_MASTERDIR {m} is the missing dir itself')
        ms = _repo_probe(m)
        if not _repo_same_repo(ms, loc):
            raise RuntimeError(f'REMOTE_MASTERDIR {m} is not a clone of {loc["origin"]} on {_repo_where()} ({json.dumps(ms)})')
        parent = os.path.dirname(d)
        rc, text = _repo_sh_rc(f'mkdir -p {_repo_q(parent)} && stat -c %d {_repo_q(parent)}', show=False)
        if rc or str(ms.get('dev')) != text.strip():
            raise RuntimeError(f'{m} and {parent} are on different filesystems (or {parent} cannot be created): '
                               f'`git clone --local` and `cp -al` would copy instead of hardlinking\n{text.strip()}')
        _repo_say(f'### creating {d} from the master {m} (git clone --local: objects hardlinked)')
        _repo_create(d, f'''
            git clone -q --local {_repo_q(m)} "$T"
            git -C "$T" remote set-url origin {_repo_q(loc["origin"])}
            ''')
    if not remote_dir_ok():
        raise RuntimeError(f'{d} still not a clone of {loc["origin"]} after creation')


# ----------------------------------------------------------------------------- remote-reset

def _repo_reset_needed(st):
    return bool(st.get('locks') or st.get('inprogress') or not st.get('index_ok') or st.get('foreign'))


def remote_reset_ok():
    st = _repo_probe(_repo_remote_dir(), health=True)
    return _repo_same_repo(st, _repo_local()) and not _repo_reset_needed(st) and not _repo_flag('DEEP_CLEAN')


def remote_reset_fix():
    d = _repo_remote_dir()
    st = _repo_probe(d, health=True)
    if not st.get('is_repo'):
        raise RuntimeError(f'{_repo_where()}:{d} is not a repo (run remote-dir first)')
    if st.get('foreign'):
        rc, text = _repo_sh_rc(_repo_dd(f'''
            own=$(stat -c %u:%g {_repo_q(d)})
            find "$(git -C {_repo_q(d)} rev-parse --absolute-git-dir)" ! -user "${{own%%:*}}" -print0 | xargs -0 -r chown -h "$own"
            '''), root=True, show=False, timeout=3600)
        _repo_say(f'### re-owned {st["foreign"]} root-owned file(s) in the git dir' + (f'\n{text}' if rc else ''))
    _repo_agent('reset', {'d': d, 'deep': _repo_flag('DEEP_CLEAN')}, lock=_repo_lock(d), timeout=3600)
    st = _repo_probe(d, health=True)
    if _repo_reset_needed(st):
        raise RuntimeError(f'{_repo_where()}:{d} still unhealthy: locks={st.get("locks")}, '
                           f'inprogress={st.get("inprogress")}, index_ok={st.get("index_ok")}, '
                           f'root-owned={st.get("foreign")}')


# ----------------------------------------------------------------------------- merge-base

def _repo_at_base(st, loc):
    return (_repo_same_repo(st, loc) and st.get('checked_out') and st.get('head') == loc['base']
            and st.get('branch', '') == loc['branch'])


def merge_base_ok():
    return _repo_at_base(_repo_probe(_repo_remote_dir()), _repo_local())


def merge_base_fix():
    loc, d = _repo_local(), _repo_remote_dir()
    st = _repo_probe(d)
    if not _repo_same_repo(st, loc):
        raise RuntimeError(f'{_repo_where()}:{d} is not a clone of {loc["origin"]} (run remote-dir first)')
    if _repo_at_base(st, loc):
        return
    b, br = loc['base'], loc['branch']
    has = f'git cat-file -e {_repo_q(b + "^{commit}")} 2>/dev/null'
    fetch = (f'{has} || git fetch -q --no-tags --no-write-fetch-head --no-recurse-submodules origin {_repo_q(b)} '
             f'|| git fetch -q --no-tags --no-recurse-submodules origin\n'
             f'git cat-file -e {_repo_q(b + "^{commit}")} || {{ echo "base {b} is not on origin: push it" >&2; exit 1; }}\n')
    if loc['origin_head']:
        # fetching a sha moves no remote-tracking ref: keep origin/<default> current (git status, tools
        # that diff against origin/master); a failure here is not fatal
        h = loc['origin_head']
        fetch += (f'git fetch -q --no-tags --no-recurse-submodules origin '
                  f'{_repo_q(f"+refs/heads/{h}:refs/remotes/origin/{h}")} || true\n')
    # git rewrites only what differs between the old and the new commit (and resets dirty files); files that left the tree are deleted via the old
    # index, whatever .gitignore says. Untracked files (build/) stay. The refresh first: checkout -f
    # rewrites every file whose stat no longer matches the index (e.g. ctime after a chown), the
    # refresh re-validates those by content so only real differences are written.
    move = ('git update-index -q --refresh >/dev/null || true\n'
            f'git -c checkout.workers=0 checkout -q -f {("-B " + _repo_q(br)) if br else "--detach"} {_repo_q(b)}\n')
    what = 'checkout -f'
    _repo_say(f'### {br or "(detached)"} @ {b[:12]} (was {st.get("branch") or "(detached)"} @ {st.get("head", "")[:12]}): {what}')
    _repo_sh(f'set -e\ncd {_repo_q(d)}\n' + fetch + move, auth=True, lock=_repo_lock(d), timeout=3600)
    st = _repo_probe(d)
    if not _repo_at_base(st, loc):
        raise RuntimeError(f'{d} still not at {b[:12]} on {br or "(detached)"}: {json.dumps(st)}')


# ----------------------------------------------------------------------------- sync (delta)

def _repo_z(out):
    return [os.fsdecode(x) for x in out.split(b'\0') if x]


def _repo_local_manifest(loc):
    """{path: [blob, x] | None} for every path where L differs from B (tracked + untracked)."""
    src, base = loc['src'], loc['base']
    diff = _repo_z(_repo_run(['git', '-C', src, 'diff', '--name-status', '-z', '--no-renames',
                    '--ignore-submodules=all', base]).stdout)
    paths = {diff[i + 1] for i in range(0, len(diff) - 1, 2)}
    for p in _repo_z(_repo_run(['git', '-C', src, 'ls-files', '-o', '--exclude-standard', '-z']).stdout):
        if p.endswith('/'):
            _repo_say(f'warning: {p} is a nested git repo inside L: not synced')
            continue
        paths.add(p)
    return {p: _repo_blob(os.path.join(src, p)) for p in sorted(paths)}


def _repo_remote_manifest(d):
    return _repo_agent('status', {'d': d}, show=False, timeout=3600)


def _repo_real_edits(repo):
    """Modified paths in a checkout, minus case-insensitive-filesystem artifacts: a path whose name
    differs only in case from another tracked path (e.g. xt_CONNMARK.h vs xt_connmark.h on macOS)
    can never be checked out faithfully there, so it is not an edit."""
    changed = [line[3:] for line in _repo_git(repo, 'status', '--porcelain', '--untracked-files=no',
                                        '--ignore-submodules=all', check=False).splitlines() if len(line) > 3]
    if not changed:
        return []
    counts = {}
    for path in _repo_git(repo, 'ls-files', check=False).splitlines():
        counts[path.lower()] = counts.get(path.lower(), 0) + 1
    return [p for p in changed if counts.get(p.lower(), 0) < 2]


def _repo_assert_submodules_unedited(src):
    """Uncommitted edits inside L's submodules cannot reach D (it holds plain pinned trees)."""
    st = _repo_z(_repo_run(['git', '-C', src, 'status', '--porcelain=v2', '-z', '--untracked-files=no',
                  '--ignore-submodules=untracked']).stdout)
    dirty = [rec.split(' ', 8)[8] for rec in st
             if rec.startswith('1 ') and len(rec.split(' ')) > 8 and rec.split(' ')[2][:1] == 'S'
             and rec.split(' ')[2][2] == 'M']
    edited = [p for p in dirty if _repo_real_edits(os.path.join(src, p))]
    if edited:
        raise RuntimeError('uncommitted edits inside submodules would not reach the remote: '
                           + ', '.join(edited) + ' — commit + push them (the pin is synced), or revert')


def _repo_diff_manifests(lm, rm):
    copy = [p for p, v in lm.items() if v is not None and (p not in rm or rm[p]['v'] != v)]
    delete = [p for p, v in lm.items() if v is None and not (p in rm and rm[p]['v'] is None)]
    restore = [p for p, r in rm.items() if p not in lm and r['tracked']]
    remove = [p for p, r in rm.items() if p not in lm and not r['tracked']]
    return copy, delete, restore, remove


def _repo_manifests_equal(lm, rm):
    return set(lm) == set(rm) and all(rm[p]['v'] == v for p, v in lm.items())


def sync_ok():
    loc, d = _repo_local(), _repo_remote_dir()
    if not _repo_at_base(_repo_probe(d), loc):
        return False
    return _repo_manifests_equal(_repo_local_manifest(loc), _repo_remote_manifest(d))


def _repo_rsync(loc, d, paths):
    host, container, user = _repo_v('RSRCTL_HOST'), _repo_v('RSRCTL_CONTAINER'), _repo_v('RSRCTL_CONTAINER_USER')
    with tempfile.NamedTemporaryFile('wb', prefix='rsrctl-files-', suffix='.lst', delete=False) as tf:
        tf.write(b''.join(os.fsencode(p) + b'\0' for p in paths))
        lst = tf.name
    try:
        # -l symlinks, -E exec bit only (no perms/owner/group/times: symlink perms differ between
        # macOS 0755 and Linux 0777 and can never be "fixed"); no -t: written files get mtime=now.
        argv = ['rsync', '-lE', '--checksum', '--from0', f'--files-from={lst}', '--itemize-changes']
        dexec = ['docker', 'exec', '-i', *(['-u', user] if user else [])]
        if host and container:
            argv += ['-e', shlex.join(['ssh', *_repo_ssh_opts()]),
                     '--rsync-path=' + shlex.join([*dexec, container, 'rsync'])]
            dest = f'{host}:{d}/'
        elif host:
            argv += ['-e', shlex.join(['ssh', *_repo_ssh_opts()])]
            dest = f'{host}:{d}/'
        else:
            dest = d + '/'
        argv += [loc['src'] + '/', dest]
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=3 * 3600)
        text = p.stdout.decode(errors='replace')
        _repo_say('$ ' + shlex.join(argv))
        if text.strip():
            _repo_say(textwrap.indent(text.rstrip(), '  '))
        return p.returncode, text
    finally:
        os.unlink(lst)


def sync_fix():
    loc, d = _repo_local(), _repo_remote_dir()
    st = _repo_probe(d)
    if not _repo_at_base(st, loc):
        raise RuntimeError(f'{_repo_where()}:{d} is not at base {loc["base"][:12]} (run merge-base first)')
    _repo_assert_submodules_unedited(loc['src'])
    lm = _repo_local_manifest(loc)
    rm = _repo_remote_manifest(d)
    copy, delete, restore, remove = _repo_diff_manifests(lm, rm)
    _repo_say(f'delta vs base {loc["base"][:12]}: local {len(lm)} path(s); remote dirty {len(rm)}; '
         f'to copy {len(copy)}, delete {len(delete)}, restore {len(restore)}, remove {len(remove)}')
    for title, items in (('restore (remote-only edits)', restore), ('remove (remote-only files)', remove),
                         ('delete (deleted locally)', delete)):
        for p in items[:20]:
            _repo_say(f'  {title}: {p}')
        if len(items) > 20:
            _repo_say(f'  {title}: ... {len(items) - 20} more')
    args = {'d': d, 'base': loc['base'], 'copy': copy, 'delete': delete, 'restore': restore, 'remove': remove}
    if copy or delete or restore or remove:
        res = _repo_agent('sync_apply', args, lock=_repo_lock(d), timeout=3600)
        if res['perm']:
            _repo_chown_paths(d, res['perm'])
            res = _repo_agent('sync_apply', args, lock=_repo_lock(d), timeout=3600)
            if res['perm']:
                raise RuntimeError('permission denied even after re-owning: ' + ', '.join(res['perm'][:20]))
    if copy:
        rc, text = _repo_rsync(loc, d, copy)
        if rc and ('ermission denied' in text or 'not permitted' in text):
            _repo_chown_paths(d, copy)
            rc, text = _repo_rsync(loc, d, copy)
        if rc:
            raise RuntimeError(f'rsync failed (exit {rc})')
    rm = _repo_remote_manifest(d)
    if not _repo_manifests_equal(lm, rm):
        left = sorted(set(lm) ^ set(rm)) + sorted(p for p in lm if p in rm and rm[p]['v'] != lm[p])
        raise RuntimeError('remote still differs after sync: ' + ', '.join(left[:20]))
    _repo_say(f'sync: {d} = base {loc["base"][:12]} + local delta ({len(lm)} path(s))')


# ----------------------------------------------------------------------------- submodules

def _repo_submodule_status(text):
    """{path: (flag, sha)} from `git submodule status [--recursive]` output."""
    out = {}
    for line in text.splitlines():
        if len(line) > 42 and line[0] in ' +-U':
            parts = line[1:].split()
            if len(parts) >= 2:
                out[parts[1]] = (line[0], parts[0])
    return out


def _repo_desired_submodules(loc):
    """{path: sha}: every submodule of L's tree (recursively where initialized); sha = L's
    checked-out commit where initialized, else the pin."""
    status = _repo_submodule_status(_repo_git(loc['src'], 'submodule', 'status', '--recursive'))
    conflicted = [p for p, (flag, _) in status.items() if flag == 'U']
    if conflicted:
        raise RuntimeError('local submodules in conflict, resolve them first: ' + ', '.join(conflicted))
    return {p: sha for p, (_, sha) in status.items()}


def _repo_local_submodules_missing(loc):
    status = _repo_submodule_status(_repo_git(loc['src'], 'submodule', 'status', '--recursive'))
    return sorted(p for p, (flag, _) in status.items() if flag in '-U')


def submodules_ok():
    loc = _repo_local()
    if not _repo_is_remote():
        return not _repo_local_submodules_missing(loc)
    d = _repo_remote_dir()
    if not _repo_same_repo(_repo_probe(d), loc) or _repo_flag('DEEP_CLEAN'):
        return False
    return not _repo_agent('submodules_ok', {'d': d, 'desired': _repo_desired_submodules(loc)}, show=False)['bad']


def submodules_fix():
    loc = _repo_local()
    if not _repo_is_remote():
        fd = _repo_local_lock(loc['src'])
        try:
            missing = _repo_local_submodules_missing(loc)
            if missing:
                _repo_run(['git', '-C', loc['src'], 'submodule', 'update', '--init', '--recursive',
                      '-j', str(_repo_jobs()), '--', *missing], show=True, capture=False, timeout=6 * 3600)
            if _repo_local_submodules_missing(loc):
                raise RuntimeError('local submodules still uninitialized: ' + ', '.join(_repo_local_submodules_missing(loc)))
        finally:
            fd.close()
        return
    d = _repo_remote_dir()
    if not _repo_same_repo(_repo_probe(d), loc):
        raise RuntimeError(f'{_repo_where()}:{d} is not a clone of {loc["origin"]} (run remote-dir first)')
    desired = _repo_desired_submodules(loc)
    m = _repo_master_dir()
    args = {'d': d, 'm': m if m and m != d else '', 'desired': desired, 'jobs': _repo_jobs(),
            'deep': _repo_flag('DEEP_CLEAN')}
    res = _repo_agent('submodules', args, auth=True, lock=_repo_lock(d), timeout=6 * 3600)
    if res['perm']:
        _repo_chown_paths(d, sorted(desired) + ['.git/modules'])
        res = _repo_agent('submodules', args, auth=True, lock=_repo_lock(d), timeout=6 * 3600)
    if res['error']:
        text, hint = res['error'], ''
        if any(s in text for s in ('Username', 'Authentication', 'could not read', 'Permission denied (publickey)')):
            hint = '\nhint: credentials — export a GITHUB_TOKEN with read access to these repos'
        elif any(s in text for s in ('not our ref', 'not found', 'unadvertised object', 'not a tree')):
            hint = '\nhint: a submodule commit is not on its origin — push it first'
        raise RuntimeError('git submodule update failed:\n' + text + hint)
    bad = _repo_agent('submodules_ok', {'d': d, 'desired': desired}, show=False)['bad']
    if bad:
        raise RuntimeError('submodules still deviate: ' + ', '.join(f'{p} ({w})' for p, w in sorted(bad.items())[:20]))


# ----------------------------------------------------------------------------- CMake presets

def _repo_presets():
    return (Path(_repo_v('RSRCTL_ASSETS')) / 'CMakePresets.json').read_bytes()


def presets_ok():
    want = hashlib.sha256(_repo_presets()).hexdigest()
    if not _repo_is_remote():
        src = Path(_repo_local()['src'])
        exclude = Path(_repo_git(str(src), 'rev-parse', '--path-format=absolute', '--git-path', 'info/exclude'))
        have = (src / 'CMakePresets.json').read_bytes() if (src / 'CMakePresets.json').is_file() else b''
        listed = exclude.is_file() and '/CMakePresets.json' in exclude.read_text().splitlines()
        return hashlib.sha256(have).hexdigest() == want and listed
    rc, text = _repo_sh_rc(_repo_dd(f'''
        cd {_repo_q(_repo_remote_dir())} || exit 1
        sha256sum CMakePresets.json 2>/dev/null | cut -d" " -f1
        grep -qx /CMakePresets.json "$(git rev-parse --git-path info/exclude)" && echo listed
        '''), show=False)
    return rc == 0 and text.split()[:2] == [want, 'listed']


def presets_fix():
    data = _repo_presets()
    if not _repo_is_remote():
        src = _repo_local()['src']
        fd = _repo_local_lock(src)
        try:
            (Path(src) / 'CMakePresets.json').write_bytes(data)
            exclude = Path(_repo_git(src, 'rev-parse', '--path-format=absolute', '--git-path', 'info/exclude'))
            exclude.parent.mkdir(parents=True, exist_ok=True)
            lines = exclude.read_text().splitlines() if exclude.is_file() else []
            if '/CMakePresets.json' not in lines:
                with exclude.open('a') as f:
                    f.write('/CMakePresets.json\n')
        finally:
            fd.close()
        _repo_say(f'presets: {src}/CMakePresets.json')
        return
    import base64
    d = _repo_remote_dir()
    _repo_sh(_repo_dd(f'''
        set -e
        cd {_repo_q(d)}
        printf %s {_repo_q(base64.b64encode(data).decode())} | base64 -d > CMakePresets.json.tmp
        mv CMakePresets.json.tmp CMakePresets.json
        ex=$(git rev-parse --git-path info/exclude); mkdir -p "$(dirname "$ex")"
        grep -qx /CMakePresets.json "$ex" 2>/dev/null || echo /CMakePresets.json >> "$ex"
        '''), show=False)
    _repo_say(f'presets: {_repo_where()}:{d}/CMakePresets.json')


# ----------------------------------------------------------------------------- compile DB link

def _repo_build_subdir():
    return f'build/$(uname -s)/{_repo_q(_repo_v("BUILD_TYPE", "release"))}'


def compile_commands_ok():
    link = f'{_repo_build_subdir()}/compile_commands.json'
    return _repo_sh_rc(f'cd {_repo_q(_repo_remote_dir())} && test "$(readlink compile_commands.json)" = "{link}"',
                  show=False)[0] == 0


def compile_commands_fix():
    _repo_sh(f'set -e\ncd {_repo_q(_repo_remote_dir())}\nln -sfn "{_repo_build_subdir()}/compile_commands.json" compile_commands.json')
