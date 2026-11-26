# Build-and-run helpers (per-step exec.py-path of resurrectool.yaml, composed with repo.py into one module: private helpers are prefixed _run_).
#
# Runs ON the target (local, docker-local, docker-ssh container) with cwd = the checkout the repo.py
# chain prepared and configured (its configure step precedes build in default-steps). Each test launcher
# takes its scenario from its own var (SMOKE_TESTS, STATELESS_TESTS, INTEGRATION_TESTS, GTESTS,
# PERF_TESTS, STYLE_CHECKS); lists are comma or space separated.
#
# resurrectool constraint: only top-level imports and defs, and no column-0 lines inside bodies.
# Resolved vars arrive as globals.

import hashlib
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path


# ----------------------------------------------------------------------------- basics

def _run_v(name, default=''):
    value = globals().get(name)
    return default if value is None or value == '' else str(value)


def _run_list(name):
    return [x for x in _run_v(name).replace(',', ' ').split() if x]


def _run_say(text=''):
    print(text, flush=True)


def _run_run(argv, *, cwd=None, env=None, check=True):
    """Run with inherited stdout/stderr (live progress); prints the copy-paste-ready command."""
    argv = [str(a) for a in argv]
    _run_say('$ ' + (f'cd {shlex.quote(str(cwd))} && ' if cwd else '') + shlex.join(argv))
    p = subprocess.run(argv, cwd=cwd, env=env)
    if check and p.returncode:
        raise RuntimeError(f'command failed (exit {p.returncode}): {shlex.join(argv)}')
    return p.returncode


def _run_repo():
    return Path.cwd()


def _run_os():
    return os.uname().sysname


def _run_build_type():
    return _run_v('BUILD_TYPE', 'debug')


def _run_build_dir():
    d = _run_repo() / 'build' / _run_os() / _run_build_type()
    if not (d / 'build.ninja').is_file():
        raise RuntimeError(f'{d}/build.ninja is missing: run the configure step (BUILD_TYPE={_run_build_type()}) first')
    return d


def _run_env():
    """Build/test env. On macOS the brew LLVM goes first on PATH, as in the configure step."""
    env = dict(os.environ)
    if _run_os() == 'Darwin':
        p = subprocess.run(['brew', '--prefix', f'llvm@{_run_v("LLVM_VERSION", "22")}'],
                           capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip():
            env['PATH'] = f'{p.stdout.strip()}/bin:{env.get("PATH", "")}'
    return env


def _run_tee(argv, env):
    """Run with live output; returns (rc, the last 200 output lines, ninja's FAILED: lines)."""
    argv = [str(a) for a in argv]
    _run_say('$ ' + shlex.join(argv))
    tail, failed = [], []
    p = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for raw in p.stdout:
        line = raw.decode(errors='replace')
        sys.stdout.write(line)
        sys.stdout.flush()
        tail = (tail + [line])[-200:]
        if line.startswith('FAILED:'):
            failed.append(line)
    return p.wait(), tail, failed


def _run_ninja(targets):
    """Build `targets`. Ninja regenerates the build dir by itself when a CMake input changed (configure
    is skipped while nothing did); if that regeneration fails, the build dir is configured the way the
    configure step does it (afresh if it must) and the build retried once."""
    env = _run_env()
    env['NINJA_STATUS'] = '[%f/%t %es | %r run] '
    argv = ['cmake', '--build', _run_build_dir(), '--target', *targets]
    rc, _, failed = _run_tee(argv, env)
    if rc and any(re.match(r'FAILED: (\[code=\d+\] )?build\.ninja\b', f) for f in failed):
        _run_say('### build: CMake could not regenerate the build dir, configuring it')
        configure()
        rc, _, _ = _run_tee(argv, env)
    if rc:
        raise RuntimeError(f'command failed (exit {rc}): {shlex.join(str(a) for a in argv)}')


def _run_binary():
    exe = _run_build_dir() / 'programs' / 'clickhouse'
    if not exe.is_file():
        raise RuntimeError(f'built binary missing: {exe} (select the build step)')
    return exe


# ----------------------------------------------------------------------------- configure + build

def _run_toolchain_changed(d, env):
    """Why the build dir needs a fresh configure, from CMake's own records: the compiler's version
    differs from the one CMake detected, or the Rust toolchain from the one it resolved. '' if not."""
    cache = d / 'CMakeCache.txt'
    entries = {}
    for line in cache.read_text(errors='replace').splitlines() if cache.is_file() else []:
        key, sep, value = line.partition('=')
        if sep and ':' in key and not line.startswith(('#', '//')):
            entries[key.split(':', 1)[0]] = value
    cxx = entries.get('CMAKE_CXX_COMPILER', '')
    recorded = ''
    for f in sorted(d.glob('CMakeFiles/*/CMakeCXXCompiler.cmake')):
        m = re.search(r'set\(CMAKE_CXX_COMPILER_VERSION "([^"]+)"\)', f.read_text(errors='replace'))
        recorded = m.group(1) if m else recorded
    if cxx and recorded:
        try:
            out = subprocess.run([cxx, '--version'], env=env, capture_output=True, text=True).stdout
        except OSError:
            out = ''
        m = re.search(r'version (\d+\.\d+\.\d+)', out)
        # major.minor.patch: CMake may record more (Apple clang: 21.0.0.21000334 for "version 21.0.0")
        if not m or m.group(1).split('.') != recorded.split('.')[:3]:
            return f'compiler {cxx}: configured with {recorded}, now {m.group(1) if m else "missing"}'
    rust = entries.get('Rust_TOOLCHAIN', '')
    if rust:
        try:
            out = subprocess.run(['rustup', 'show', 'active-toolchain'], cwd=_run_repo(), env=env,
                                 capture_output=True, text=True).stdout.split()
        except OSError:
            out = []
        if out and out[0] != rust and not out[0].startswith(rust + '-'):
            return f'Rust toolchain: configured with {rust}, now {out[0]}'
    return ''


def _run_configure_stamp():
    """What `cmake --preset` takes besides the sources and the toolchain: the preset file and the build type."""
    presets = _run_repo() / 'CMakePresets.json'
    h = hashlib.sha256(presets.read_bytes() if presets.is_file() else b'')
    h.update(b'\0' + _run_build_type().encode())
    return h.hexdigest()


def _run_regen_inputs(d):
    """The inputs of ninja's `build build.ninja: RERUN_CMAKE ...` edge, i.e. every file CMake read: the
    CMakeLists.txt / *.cmake files, configure_file() templates, CMakeFiles/cmake.verify_globs. None if
    the edge is not there."""
    data = (d / 'build.ninja').read_bytes()
    i = data.find(b'\nbuild build.ninja')
    if i < 0:
        return None
    j = data.find(b'\n', i + 1)
    line = data[i + 1:j if j >= 0 else len(data)].decode(errors='replace')
    _, sep, deps = line.partition(': RERUN_CMAKE')
    if not sep:
        return None
    out = []
    for tok in re.split(r'(?<!\$) ', deps):
        if tok and tok not in ('|', '||'):
            p = Path(tok.replace('$ ', ' ').replace('$:', ':').replace('$$', '$'))
            out.append(p if p.is_absolute() else d / p)
    return out


def _run_cmake_inputs_changed(d, env):
    """Why ninja would re-run CMake in `d`, by ninja's own rule: a regeneration input is newer than
    build.ninja. Globbed source dirs are re-checked first the way ninja does it (VerifyGlobs.cmake touches
    cmake.verify_globs on a mismatch). '' if nothing changed."""
    verify = d / 'CMakeFiles' / 'VerifyGlobs.cmake'
    if verify.is_file():
        p = subprocess.run(['cmake', '-P', str(verify)], env=env, capture_output=True, text=True)
        if p.returncode:
            return f'{verify} failed (exit {p.returncode})'
    inputs = _run_regen_inputs(d)
    if inputs is None:
        return 'build.ninja has no CMake regeneration rule'
    built = (d / 'build.ninja').stat().st_mtime_ns
    for f in inputs:
        try:
            if f.stat().st_mtime_ns > built:
                return f'{f} changed'
        except OSError:
            return f'{f} is missing'
    return ''


def configure_ok():
    """skip-if of configure: the build dir is configured, by this preset and build type, with the same
    toolchain, and none of CMake's inputs changed since. Then `cmake --preset` would only spend a minute
    rewriting build.ninja; whatever changes later (a CMakeLists.txt, a new source in a globbed dir) ninja
    regenerates by itself in the build step."""
    if _run_v('RECONFIGURE') in ('1', 'true', 'yes'):
        return False
    d = _run_repo() / 'build' / _run_os() / _run_build_type()
    stamp = d / '.rsrctl-configure'
    if not ((d / 'build.ninja').is_file() and (d / 'CMakeCache.txt').is_file() and stamp.is_file()):
        return False
    if stamp.read_text().strip() != _run_configure_stamp():
        _run_say('configure: the preset or build type changed since the last configure')
        return False
    env = _run_env()
    why = _run_toolchain_changed(d, env) or _run_cmake_inputs_changed(d, env)
    if why:
        _run_say(f'configure: {why}')
        return False
    return True


def configure():
    """`cmake --preset <BUILD_TYPE>` (skipped by configure_ok() while nothing it depends on changed). The
    build dir is derived state: when it does not configure (options cached from an older source, a moved
    checkout...) or the toolchain differs from the one it was configured with, it is configured afresh
    (`--fresh` drops only the cache: objects and ccache stay, so only what really changed rebuilds). A
    successful configure leaves the stamp configure_ok() compares against."""
    env = _run_env()
    d = _run_repo() / 'build' / _run_os() / _run_build_type()
    argv = ['cmake', '--preset', _run_build_type()]
    why = 'RECONFIGURE=1' if _run_v('RECONFIGURE') in ('1', 'true', 'yes') else _run_toolchain_changed(d, env)
    stamp = d / '.rsrctl-configure'
    stamp.unlink(missing_ok=True)
    if not why:
        rc, _, _ = _run_tee(argv, env)
        if rc == 0:
            stamp.write_text(_run_configure_stamp() + '\n')
            return
        if not (d / 'CMakeCache.txt').is_file():
            raise RuntimeError(f'cmake --preset failed (exit {rc}) on a new build dir: the sources do not configure')
        why = 'the existing build dir does not configure'
    _run_say(f'### configure --fresh: {why}')
    rc, _, _ = _run_tee(argv + ['--fresh'], env)
    if rc:
        raise RuntimeError(f'cmake --preset --fresh failed (exit {rc}): the sources do not configure')
    stamp.write_text(_run_configure_stamp() + '\n')



def build():
    _run_ninja(_run_list('BUILD_TARGET') or ['clickhouse'])


# ----------------------------------------------------------------------------- local server (smoke + macOS stateless)

def _run_free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def _run_smoke_config(tcp, http):
    return textwrap.dedent(f'''\
        <clickhouse>
            <logger><level>information</level><console>true</console></logger>
            <listen_host>127.0.0.1</listen_host>
            <http_port>{http}</http_port>
            <tcp_port>{tcp}</tcp_port>
            <path>ch-data/</path>
            <tmp_path>tmp/</tmp_path>
            <user_files_path>ch-user-files/</user_files_path>
            <access_control_path>ch-data/access/</access_control_path>
            <mlock_executable>false</mlock_executable>
            <users>
                <default>
                    <password></password>
                    <networks><ip>::/0</ip></networks>
                    <profile>default</profile><quota>default</quota>
                    <access_management>1</access_management>
                </default>
            </users>
            <profiles><default /></profiles>
            <quotas><default /></quotas>
        </clickhouse>
        ''')


def _run_smoke_sql():
    return textwrap.dedent('''\
        SELECT 1;
        SELECT count() FROM system.databases WHERE name = 'system';
        DROP TABLE IF EXISTS _rsrctl_smoke;
        CREATE TABLE _rsrctl_smoke (x UInt64) ENGINE = MergeTree ORDER BY x;
        INSERT INTO _rsrctl_smoke VALUES (1),(2),(3);
        SELECT count() FROM _rsrctl_smoke;
        OPTIMIZE TABLE _rsrctl_smoke FINAL;
        SELECT sum(x) FROM _rsrctl_smoke;
        DROP TABLE _rsrctl_smoke;
        ''')


def _run_smoke_reference():
    return '1\n1\n3\n6\n'


def _run_with_server(body):
    """Start a throwaway server from the built binary on free ports, call body(exe, config, env),
    then scan its log for <Fatal> and always stop it."""
    exe = _run_binary()
    d = _run_build_dir() / 'rsrctl-server'
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    tcp, http = _run_free_port(), _run_free_port()
    config = d / 'config.xml'
    config.write_text(_run_smoke_config(tcp, http))
    log = d / 'server.log'
    env = _run_env()
    env.update(CLICKHOUSE_HOST='127.0.0.1', CLICKHOUSE_PORT_TCP=str(tcp), CLICKHOUSE_PORT_HTTP=str(http))
    _run_say(f'$ cd {d} && {exe} server --config-file {config} > {log} 2>&1 &   # tcp {tcp}, http {http}')
    with log.open('wb') as fh:
        proc = subprocess.Popen([str(exe), 'server', '--config-file', str(config)], cwd=d,
                                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                start_new_session=True)
    try:
        for _ in range(120):
            if proc.poll() is not None:
                raise RuntimeError(f'server exited (rc {proc.returncode}); see {log}')
            r = subprocess.run([str(exe), 'client', '--host', '127.0.0.1', '--port', str(tcp),
                                '--connect_timeout', '1', '-q', 'SELECT 1'], capture_output=True)
            if r.returncode == 0 and r.stdout == b'1\n':
                break
            time.sleep(1)
        else:
            raise RuntimeError(f'server not ready in 120s; see {log}')
        body(exe, config, env)
        if '<Fatal>' in log.read_text(errors='replace'):
            raise RuntimeError(f'<Fatal> in server log: {log}')
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def _run_clickhouse_test(exe, config, env, tests):
    _run_run([sys.executable, 'tests/clickhouse-test', '-b', exe, '--configserver', config,
          '-q', 'tests/queries', '--no-zookeeper', '--no-shard', *tests], cwd=_run_repo(), env=env)


def smoke():
    tests = _run_list('SMOKE_TESTS')
    if not tests:
        raise RuntimeError('SMOKE_TESTS is empty: pass -D SMOKE_TESTS=<test,...>')

    def body(exe, config, env):
        port = env['CLICKHOUSE_PORT_TCP']
        _run_say(f'$ {exe} client --host 127.0.0.1 --port {port} < smoke.sql   # vs the embedded reference')
        r = subprocess.run([str(exe), 'client', '--host', '127.0.0.1', '--port', port],
                           input=_run_smoke_sql().encode(), capture_output=True)
        out = r.stdout.decode(errors='replace')
        if r.returncode or out != _run_smoke_reference():
            raise RuntimeError(f'smoke SQL differs (rc {r.returncode}): got {out!r}, want '
                               f'{_run_smoke_reference()!r}\n{r.stderr.decode(errors="replace")[-2000:]}')
        _run_say('smoke SQL: ok')
        _run_clickhouse_test(exe, config, env, tests)

    _run_with_server(body)


# ----------------------------------------------------------------------------- praktika (Linux containers)

def _run_wait_docker():
    for _ in range(60):
        if subprocess.run(['docker', 'info'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError('nested Docker daemon is unavailable (see /tmp/dockerd.log)')


def _run_praktika(job, *, tests=(), path=None):
    repo = _run_repo()
    argv = [sys.executable, '-m', 'ci.praktika', 'run', job]
    if path:
        argv += ['--path', path]
    if tests:
        argv += ['--test', *tests]
    # Nested Docker sees the same filesystem as its parent container.
    tmp = repo / 'ci' / 'tmp' / 'praktika'
    tmp.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, TMPDIR=str(tmp), PRAKTIKA_HOST_WORKDIR=str(repo))
    _run_say(f'$ export TMPDIR={shlex.quote(str(tmp))} PRAKTIKA_HOST_WORKDIR={shlex.quote(str(repo))}')
    _run_run(argv, cwd=repo, env=env)


def _run_required(name):
    items = _run_list(name)
    if not items:
        raise ValueError(f'{name} is empty: pass -D {name}=<test>[,<test>...]')
    return items


# ----------------------------------------------------------------------------- test steps

def stateless():
    tests = _run_required('STATELESS_TESTS')
    if _run_os() == 'Darwin':     # praktika jobs are Linux-only: run against a local throwaway server
        _run_with_server(lambda exe, config, env: _run_clickhouse_test(exe, config, env, tests))
        return
    _run_wait_docker()
    _run_praktika('functional', tests=tests, path=_run_binary().parent)


def integration():
    tests = _run_required('INTEGRATION_TESTS')
    _run_wait_docker()
    _run_praktika('integration', tests=tests, path=_run_binary())


def gtest():
    _run_ninja(['unit_tests_dbms'])
    exe = _run_build_dir() / 'src' / 'unit_tests_dbms'
    if not exe.is_file():
        raise RuntimeError(f'gtest binary missing after build: {exe}')
    # empty GTESTS = all but the live-AI tests (they need a paid API key)
    filters = _run_list('GTESTS') or ['-AITestFixture.*']
    argv = [exe, f'--gtest_filter={":".join(filters)}']
    _run_run(argv, cwd=_run_repo(), env=_run_env())


def _run_perf_report_files(wd):
    keep = ('.html', '.svg', '.png', '.tsv', '.txt', '.json')
    for f in wd.rglob('*'):
        rel = f.relative_to(wd)
        if f.is_file() and f.suffix in keep and f.stat().st_size <= 20 * 1024 * 1024 \
                and not any(p in ('db', 'left', 'right', 'tmp') for p in rel.parts[:-1]):
            yield f, rel


def perf():
    pattern = _run_list('PERF_TESTS')
    if len(pattern) > 1:
        raise ValueError(f'PERF_TESTS takes one pattern (the perf job --test is single-valued), got {pattern}')
    if _run_os() != 'Linux' or _run_build_type() != 'release':
        raise RuntimeError('perf needs a Linux release build (-D BUILD_TYPE=release)')
    exe = _run_binary()
    repo = _run_repo()
    dest = repo / 'ci' / 'tmp' / 'clickhouse'
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    os.link(exe, dest)
    conf = repo / 'tests' / 'performance' / 'scripts' / 'config' / 'config.d'
    conf.mkdir(parents=True, exist_ok=True)
    (conf / 'zzzz_listen_try.xml').write_text(
        '<clickhouse><listen_host>127.0.0.1</listen_host><listen_try>true</listen_try></clickhouse>\n')
    arch = 'arm' if os.uname().machine in ('aarch64', 'arm64') else 'amd'
    _run_wait_docker()
    try:
        _run_praktika(f'Performance Comparison ({arch}_release, master_head, 1/6)', tests=pattern)
    finally:
        # Small human-readable subset (no datasets / server dirs) for the artifact pull.
        wd, out = repo / 'ci' / 'tmp' / 'perf_wd', repo / 'ci' / 'tmp' / 'rsrctl-perf-report'
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)
        if wd.is_dir():
            for f, rel in _run_perf_report_files(wd):
                (out / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, out / rel)
        # Fixed in-container copy: the docker-ssh artifact pull needs a literal path (keys are not
        # var-substituted); /tmp is per container, so parallel clones never collide.
        pull = Path('/tmp/rsrctl-perf-report')
        shutil.rmtree(pull, ignore_errors=True)
        shutil.copytree(out, pull)
        _run_say(f'perf report: {out}')


def style():
    checks = _run_list('STYLE_CHECKS')
    _run_wait_docker()
    for check in checks or ['']:     # check_style.py --test is one substring pattern: one run per check
        _run_praktika('Style check', tests=[check] if check else [])
