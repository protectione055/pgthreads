"""Docker sandboxes: a container with a patch set applied, PostgreSQL built
and a server running in it, for a person (docker exec ... psql) or an agent
(sandbox_exec over MCP).

Patches from the mailing list are code nobody has reviewed yet, so they are
built and run only inside the container:

- the container gets no network, no host directory, no Docker socket and no
  capabilities, and has memory, CPU and process limits;
- every docker call is an argument list, never a shell string, and nothing
  that came from a mail (file names, subjects) is put on a command line: the
  patches travel as a tar stream on stdin under names made up here;
- patches go in with `docker cp -`, not a bind mount, so this also works when
  pgthreads itself runs in a container that talks to the host's Docker
  through its socket, or to a remote DOCKER_HOST.
"""

import argparse
import io
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
import time

from .patch import Error, NotFound

IMAGE = os.environ.get('PGTHREADS_SANDBOX_IMAGE', 'pgthreads-sandbox:latest')
PREFIX = 'pgthreads-sb-'
LABEL = 'org.pgthreads.sandbox'
NAME_RE = re.compile(r'^pgthreads-sb-[0-9a-f]{6}$')
DOCKERFILE = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'docker', 'Dockerfile')

HOME = '/home/pg'
SRC = HOME + '/postgres'
BUILD = HOME + '/build'
PGDATA = HOME + '/data'
PATCH_DIR = '/tmp/pgthreads-patches'

STEPS = ('start', 'copy', 'apply', 'build', 'initdb', 'server')
# When the patch does not apply to the image's master, try once more on the
# newest master: these two steps go in after 'apply', which becomes 'retried'.
RETRY_STEPS = ('refresh', 'reapply')
LOG_TAIL = 6000             # characters of each step's log kept in the state
EXEC_LIMIT = 200000         # bytes of output sandbox_exec returns
MAX_EXEC_TIMEOUT = 3600


class SandboxError(Error):
    status = 409


class SandboxDisabled(Error):
    status = 403


class Unavailable(SandboxError):
    status = 503


def sandbox_enabled():
    val = os.environ.get('PGTHREADS_ENABLE_SANDBOX', '1').strip().lower()
    return val not in ('0', 'false', 'no', 'off')


def _env_int(name, default):
    try:
        return int(os.environ.get(name, ''))
    except ValueError:
        return default


def default_limits():
    cpus = max(1, min(4, os.cpu_count() or 2))
    return {
        'memory': os.environ.get('PGTHREADS_SANDBOX_MEMORY', '4g'),
        'cpus': _env_int('PGTHREADS_SANDBOX_CPUS', cpus),
        'pids': _env_int('PGTHREADS_SANDBOX_PIDS', 4096),
        'max': _env_int('PGTHREADS_SANDBOX_MAX', 3),
        'refresh': os.environ.get('PGTHREADS_SANDBOX_REFRESH', '1') != '0',
    }


# ------------------------------------------------------------ docker CLI

class Result:
    def __init__(self, code, out, timed_out=False, truncated=0):
        self.code = code            # None when it was killed
        self.out = out
        self.timed_out = timed_out
        self.truncated = truncated  # bytes of output dropped from the middle

    @property
    def ok(self):
        return self.code == 0 and not self.timed_out


IN_CONTAINER_HINT = (
    'pgthreads runs in a container here. To make sandboxes it needs the '
    "host's Docker socket: add -v /var/run/docker.sock:/var/run/docker.sock "
    '(compose.yaml does), or set DOCKER_HOST. Everything else in pgthreads '
    'works without it.')


def in_container():
    return os.path.exists('/.dockerenv')


def find_docker():
    exe = os.environ.get('PGTHREADS_DOCKER')
    if exe:
        return exe
    exe = shutil.which('docker')
    if exe:
        return exe
    for p in ('/usr/local/bin/docker', '/opt/homebrew/bin/docker',
              '/Applications/Docker.app/Contents/Resources/bin/docker',
              '/usr/bin/docker'):
        if os.access(p, os.X_OK):
            return p
    return None


class Docker:
    """Runs the docker CLI.  It is the only thing here that starts a
    process, so the tests put a fake in its place.  DOCKER_HOST and the
    docker context come from the environment as usual."""

    def __init__(self, exe=None):
        self.exe = exe or find_docker()

    def run(self, args, input=None, timeout=None, limit=None):
        if not self.exe:
            raise Unavailable('docker was not found')
        assert all(isinstance(a, str) for a in args), args
        try:
            p = subprocess.Popen(
                [self.exe] + list(args), stdin=subprocess.PIPE if input
                is not None else subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            raise Unavailable('cannot run %s: %s' % (self.exe, e))
        keep = _Keep(limit)
        reader = threading.Thread(target=keep.drain, args=(p.stdout,),
                                  daemon=True)
        reader.start()
        if input is not None:
            try:
                p.stdin.write(input)
            except (BrokenPipeError, OSError):
                pass
            try:
                p.stdin.close()
            except OSError:
                pass
        timed_out = False
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            p.kill()
            p.wait()
        reader.join(5)
        try:
            p.stdout.close()
        except OSError:
            pass
        return Result(None if timed_out else p.returncode, keep.text(),
                      timed_out, keep.dropped)


class _Keep:
    """Keeps the start and the end of a stream, at most `limit` bytes."""

    def __init__(self, limit):
        self.limit = limit
        self.head = bytearray()
        self.tail = bytearray()
        self.dropped = 0

    def drain(self, f):
        while True:
            chunk = f.read(65536)
            if not chunk:
                return
            self.add(chunk)

    def add(self, chunk):
        if self.limit is None:
            self.head += chunk
            return
        half = self.limit // 2
        room = half - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
        self.tail += chunk
        if len(self.tail) > half:
            cut = len(self.tail) - half
            self.dropped += cut
            del self.tail[:cut]

    def text(self):
        out = bytes(self.head)
        if self.dropped:
            out += b'\n[... %d bytes of output left out ...]\n' % self.dropped
        out += bytes(self.tail)
        return out.decode('utf-8', 'replace')


# ------------------------------------------------------------ helpers

_ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')


def _plain(text):
    return _ANSI.sub('', text)


def _tail(text, n=LOG_TAIL):
    return text if len(text) <= n else '[...]\n' + text[-n:]


def _pick(text, pattern, n):
    rx = re.compile(pattern)
    out = []
    for line in text.splitlines():
        if rx.search(line) and line.strip() not in out:
            out.append(line.strip())
            if len(out) >= n:
                break
    return out


def patch_tar(patches):
    """A tar stream with the patches under made-up names, readable by the
    sandbox user.  `patches` is a list of (name, bytes); the name is kept
    only in pgthreads' own state, never inside the container."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w', format=tarfile.USTAR_FORMAT) \
            as tar:
        d = tarfile.TarInfo(os.path.basename(PATCH_DIR))
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        d.mtime = int(time.time())
        tar.addfile(d)
        for i, (_, data) in enumerate(patches, 1):
            ti = tarfile.TarInfo('%s/%04d.patch' % (d.name, i))
            ti.size = len(data)
            ti.mode = 0o644
            ti.mtime = d.mtime
            tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


_SEQ = re.compile(r'(?:^|[-_.])(\d{4})-')
_BRANCH = re.compile(r'(?i)(?:^|[-_.])(REL_?\d+(?:_\d+)?(?:_STABLE)?|master)'
                     r'(?=$|[-_.])')


def order_patches(patches):
    """Pick and order the files of a patch set for master.

    Mail attachments come in any order, and a set often carries the same fix
    once per branch ("v3-REL_17-0001-...", "...-REL_16.patch.txt").  Files
    named for another branch are left out, unless every file is; the rest
    are sorted by their format-patch number.  Returns (chosen, skipped),
    skipped as (name, reason)."""
    def branch(n):
        m = _BRANCH.search(n)
        return m.group(1) if m else None
    tagged = [(n, d, branch(n)) for n, d in patches]
    other = [t for t in tagged if (t[2] or 'master').lower() != 'master']
    keep = [t for t in tagged if (t[2] or 'master').lower() == 'master']
    skipped = []
    if other and keep:
        skipped = [(n, 'named for %s, not master' % b) for n, _, b in other]
    else:
        keep = tagged

    def seq(t):
        m = _SEQ.search(t[0])
        return int(m.group(1)) if m else 10000
    keep = sorted(keep, key=seq)            # stable: mail order otherwise
    return [(n, d) for n, d, _ in keep], skipped


def commands(name, docker_host=None):
    """What a person types to get into a sandbox."""
    pre = 'docker '
    if docker_host:
        pre = 'DOCKER_HOST=%s docker ' % shlex.quote(docker_host)
    return {'psql': pre + 'exec -it %s psql' % name,
            'shell': pre + 'exec -it %s bash' % name,
            'regress': pre + 'exec -it %s meson test -C %s --suite setup '
                             '--suite regress' % (name, BUILD),
            'destroy': 'pgthreads sandbox destroy %s' % name}


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# ------------------------------------------------------------ sandboxes

class Sandboxes:
    """Sandboxes for one pgthreads data directory.  State lives in
    <data dir>/sandboxes/<name>.json, so `pgthreads sandbox` on the command
    line and the server see the same ones."""

    def __init__(self, data_dir, docker=None, image=None, limits=None,
                 clock=time.time):
        self.dir = os.path.join(os.path.expanduser(data_dir), 'sandboxes')
        self.docker = docker or Docker()
        self.image = image or IMAGE
        self.limits = dict(default_limits(), **(limits or {}))
        self.clock = clock
        self._lock = threading.Lock()
        self._threads = {}
        self._cancel = set()
        self._check = (0, None)
        self._image_build = None

    # ---- docker and the image

    def check(self, fresh=False):
        """Is docker there and answering?  Cached for a few seconds."""
        at, res = self._check
        if res is not None and not fresh and self.clock() - at < 5:
            return res
        host = os.environ.get('DOCKER_HOST')
        if not self.docker.exe:
            res = {'ok': False, 'error': 'Docker was not found on this '
                   'machine.',
                   'hint': 'Install Docker Desktop (macOS, Windows) or Docker '
                           'Engine (Linux), or set PGTHREADS_DOCKER to the '
                           'docker binary. Everything else in pgthreads works '
                           'without it.'}
        else:
            r = self.docker.run(['version', '--format',
                                 '{{.Server.Version}}'], timeout=15)
            if r.ok:
                res = {'ok': True, 'version': r.out.strip(),
                       'docker_host': host}
            else:
                why = 'timed out' if r.timed_out else r.out.strip()
                res = {'ok': False,
                       'error': 'Cannot reach the Docker daemon: %s' % why,
                       'hint': 'Start Docker Desktop, or point DOCKER_HOST at '
                               'a running daemon%s. Everything else in '
                               'pgthreads works without it.' % (
                                   ' (now %s)' % host if host else '')}
                if in_container() and not host:
                    res['hint'] = IN_CONTAINER_HINT
        self._check = (self.clock(), res)
        return res

    def _need_docker(self):
        c = self.check()
        if not c['ok']:
            raise Unavailable('%s %s' % (c['error'], c['hint']))

    def image_info(self):
        r = self.docker.run(['image', 'inspect', self.image], timeout=30)
        info = {'name': self.image, 'present': False}
        if self._image_build:
            info['build'] = self._image_build_view()
        if not r.ok:
            return info
        try:
            j = json.loads(r.out)[0]
        except (ValueError, IndexError, KeyError):
            return info
        info.update(present=True, id=j.get('Id', '')[:19],
                    created=j.get('Created', '')[:19],
                    size_mb=int(j.get('Size', 0) / 1e6))
        return info

    def _image_build_view(self):
        b = dict(self._image_build)
        b['log'] = _tail(b.get('log', ''), 3000)
        return b

    def build_image(self, wait=True, pull=False, on_line=None):
        """docker build with the Dockerfile on stdin (no build context)."""
        self._need_docker()
        with open(DOCKERFILE, 'rb') as f:
            dockerfile = f.read()
        with self._lock:
            if self._image_build and self._image_build['state'] == 'running':
                raise SandboxError('the image is being built already')
            self._image_build = {'state': 'running', 'started': self.clock(),
                                 'log': ''}
        args = ['build', '--progress=plain', '-t', self.image]
        if pull:
            args += ['--pull', '--no-cache']
        args.append('-')

        def go():
            r = self.docker.run(args, input=dockerfile, timeout=3600,
                                limit=400000)
            b = self._image_build
            b['log'] = r.out
            b['seconds'] = round(self.clock() - b['started'], 1)
            b['state'] = 'ok' if r.ok else 'failed'
            if not r.ok:
                b['error'] = ('timed out after an hour' if r.timed_out else
                              '\n'.join(_pick(r.out, r'(ERROR|error:|failed)',
                                              8)) or 'docker build failed')
            if on_line:
                on_line(r.out)
        if wait:
            go()
        else:
            threading.Thread(target=go, daemon=True).start()
        return self._image_build_view()

    def remove_image(self):
        self._need_docker()
        r = self.docker.run(['ps', '-a', '--filter', 'label=%s=1' % LABEL,
                             '--filter', 'ancestor=%s' % self.image,
                             '--format', '{{.Names}}'], timeout=30)
        users = sorted(set(r.out.split())) if r.ok else []
        if users:
            raise SandboxError('destroy the sandboxes that use %s first: %s'
                               % (self.image, ', '.join(users)))
        r = self.docker.run(['image', 'rm', self.image], timeout=120)
        if not r.ok and 'No such image' not in r.out:
            raise SandboxError('docker image rm failed: %s' % r.out.strip())
        return {'removed': self.image}

    # ---- state on disk

    def _path(self, name):
        return os.path.join(self.dir, name + '.json')

    def _save(self, st):
        os.makedirs(self.dir, exist_ok=True)
        tmp = self._path(st['name']) + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self._path(st['name']))

    def _load(self, name):
        try:
            with open(self._path(name), encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _names_on_disk(self):
        try:
            return sorted(n[:-5] for n in os.listdir(self.dir)
                          if n.endswith('.json') and NAME_RE.match(n[:-5]))
        except OSError:
            return []

    def _containers(self):
        """{name: state} of the containers that carry our label."""
        r = self.docker.run(['ps', '-a', '--filter', 'label=%s=1' % LABEL,
                             '--format', '{{.Names}}\t{{.State}}'],
                            timeout=30)
        if not r.ok:
            return {}
        out = {}
        for line in r.out.splitlines():
            parts = line.strip().split('\t')
            if len(parts) == 2 and NAME_RE.match(parts[0]):
                out[parts[0]] = parts[1]
        return out

    def _view(self, st, containers=None):
        st = dict(st)
        if st['state'] == 'creating' and st.get('pid') != os.getpid() and \
                not _pid_alive(st.get('pid') or 0):
            st['state'] = 'interrupted'
            st['error'] = 'pgthreads stopped while this sandbox was being ' \
                          'made. Destroy it and make a new one.'
        if containers is not None:
            st['container'] = containers.get(st['name'], 'gone')
            # while it is being made the container may not be there yet,
            # or be replaced (refresh); the steps report that themselves
            if st['container'] == 'gone' and st['state'] == 'ready':
                st['state'] = 'gone'
                st['error'] = 'the container is not there any more'
        st['commands'] = commands(st['name'], os.environ.get('DOCKER_HOST'))
        return st

    def _check_name(self, name):
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise NotFound('no sandbox %r; names look like %s1a2b3c' % (
                name, PREFIX))

    def _is_ours(self, name):
        r = self.docker.run(['inspect', '--format',
                             '{{index .Config.Labels "%s"}}' % LABEL, name],
                            timeout=30)
        return r.ok and r.out.strip() == '1'

    def _check_owner(self, st, owner_key=None):
        if owner_key is not None and str(st.get('owner_key', '0')) != str(owner_key):
            raise NotFound('no sandbox %r' % st.get('name'))

    # ---- what callers use

    def list(self, topic=None, owner_key=None):
        names = self._names_on_disk()
        containers = self._containers() if names else {}
        out = []
        for n in names:
            st = self._load(n)
            if not st:
                continue
            if owner_key is not None and str(st.get('owner_key', '0')) != str(owner_key):
                continue
            if topic is None or st.get('topic') == topic:
                out.append(self._view(st, containers))
        out.sort(key=lambda s: -s.get('created', 0))
        return out

    def status(self, name, wait=0, owner_key=None):
        self._check_name(name)
        deadline = self.clock() + max(0, min(wait or 0, 600))
        while True:
            st = self._load(name)
            if st is None:
                raise NotFound('no sandbox %r' % name)
            self._check_owner(st, owner_key)
            if st['state'] != 'creating' or self.clock() >= deadline:
                break
            time.sleep(1)
        return self._view(st, self._containers())

    def create(self, patches, topic=None, set_id=None, subject=None,
               wait=False, on_step=None, skipped=(), owner_key='0'):
        """Start a sandbox for `patches`, a list of (file name, bytes) in
        the order they apply.  Returns its state; with wait=False the work
        goes on in a thread and status() follows it."""
        if not patches:
            raise SandboxError('there is no patch to apply')
        self._need_docker()
        if not self.image_info()['present']:
            raise Unavailable(
                'The sandbox image %s is not built yet. Build it with '
                '"pgthreads sandbox image build" or the Build image button. '
                'It takes a few minutes and about 1.5 GB.' % self.image)
        with self._lock:
            busy = set(self._containers()) | {
                n for n in self._names_on_disk()
                if (self._load(n) or {}).get('state') == 'creating'}
            if len(busy) >= self.limits['max']:
                raise SandboxError(
                    'there are %d sandboxes already (at most %d): %s. '
                    'Destroy one first.' % (len(busy), self.limits['max'],
                                            ', '.join(sorted(busy))))
            name = PREFIX + secrets.token_hex(3)
            now = self.clock()
            st = {'name': name, 'state': 'creating', 'image': self.image,
                  'owner_key': str(owner_key if owner_key is not None else '0'),
                  'topic': topic, 'set': set_id, 'subject': subject,
                  'patches': [p[0] for p in patches], 'created': now,
                  'skipped': [{'patch': n, 'why': w} for n, w in skipped],
                  'pid': os.getpid(), 'base': None, 'error': None,
                  'steps': [{'name': s, 'state': 'pending'} for s in STEPS]}
            self._save(st)
        if wait:
            self._work(st, patches, on_step)
        else:
            t = threading.Thread(target=self._work, args=(st, patches,
                                                          on_step),
                                 daemon=True)
            self._threads[name] = t
            t.start()
        return self._view(self._load(name) or st)

    def _exec(self, name, argv, timeout, input=None, limit=None, user=None,
              workdir=SRC):
        args = ['exec']
        if input is not None:
            args.append('-i')
        args += ['-u', user or 'pg', '-w', workdir, name]
        return self.docker.run(args + argv, input=input, timeout=timeout,
                               limit=limit)

    def _work(self, st, patches, on_step=None):
        name = st['name']
        logdir = os.path.join(self.dir, name)
        os.makedirs(logdir, exist_ok=True)

        def save():
            # destroy() removes the state; do not bring it back
            if name not in self._cancel:
                self._save(st)

        def step(sname, fn, may_fail=False):
            s = next(x for x in st['steps']
                     if x['name'] == sname and x['state'] == 'pending')
            if name in self._cancel:
                raise _Stop('destroyed while it was being made')
            s.update(state='running', started=self.clock())
            save()
            if on_step:
                on_step(st, s)
            ok, log, summary = fn()
            s.update(state='ok' if ok else 'failed',
                     seconds=round(self.clock() - s['started'], 1),
                     log=_tail(log))
            if summary:
                s['summary'] = summary
            with open(os.path.join(logdir, s['name'] + '.log'), 'w',
                      encoding='utf-8') as f:
                f.write(log)
            save()
            if on_step:
                on_step(st, s)
            if not ok and not may_fail:
                raise _Stop(summary or '%s failed' % s['name'])
            return ok

        try:
            step('start', lambda: self._start(name))
            step('copy', lambda: self._copy(name, patches))
            if not step('apply', lambda: self._apply(st, patches),
                        may_fail=self.limits['refresh']):
                # The image's master may be older than the patch.  Fetch
                # the newest master in a new container, before any patch
                # is in it, cut the network, then apply again.
                first = next(x for x in st['steps'] if x['name'] == 'apply')
                first['state'] = 'retried'
                first['summary'] = first.get('summary', '').split(
                    '\nIt may be written for')[0]
                k = st['steps'].index(first) + 1
                st['steps'][k:k] = [{'name': n, 'state': 'pending'}
                                    for n in RETRY_STEPS]
                save()
                step('refresh', lambda: self._refresh(st, first))
                step('reapply', lambda: self._reapply(st, patches))
            step('build', lambda: self._build(name))
            step('initdb', lambda: self._initdb(name))
            step('server', lambda: self._server(name))
            st['state'] = 'ready'
            st['ready_seconds'] = round(self.clock() - st['created'], 1)
        except _Stop as e:
            st['state'] = 'failed'
            st['error'] = str(e)
            for s in st['steps']:
                if s['state'] in ('pending', 'running'):
                    s['state'] = 'skipped'
        except Exception as e:      # keep the state honest
            st['state'] = 'failed'
            st['error'] = 'internal error: %r' % (e,)
        if name in self._cancel:
            self._cancel.discard(name)
            return
        self._save(st)
        if on_step:
            on_step(st, None)

    # ---- the steps; each returns (ok, log, summary)

    def _start(self, name, network='none'):
        lim = self.limits
        args = ['run', '-d', '--name', name, '--hostname', 'sandbox',
                '--label', '%s=1' % LABEL,
                '--network', network,
                '--memory', str(lim['memory']),
                '--memory-swap', str(lim['memory']),
                '--cpus', str(lim['cpus']),
                '--pids-limit', str(lim['pids']),
                '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges',
                '--init', '--user', 'pg',
                self.image, 'sleep', 'infinity']
        r = self.docker.run(args, timeout=120)
        return r.ok, r.out, None if r.ok else \
            'docker run failed: %s' % r.out.strip()[-500:]

    def _copy(self, name, patches):
        r = self.docker.run(['cp', '-', '%s:/tmp' % name],
                            input=patch_tar(patches), timeout=120)
        return r.ok, r.out or 'copied %d patch file(s) to %s\n' % (
            len(patches), PATCH_DIR), None if r.ok else \
            'could not copy the patches in: %s' % r.out.strip()[-500:]

    def _apply(self, st, patches):
        name = st['name']
        log = []
        r = self._exec(name, ['git', 'log', '-1', '--format=%H %cs'], 60)
        if r.ok and r.out.split():
            st['base'] = r.out.split()[0]
            st['base_date'] = (r.out.split() + [''])[1]
        st['applied'] = []
        n = len(patches)
        for i, (fname, _) in enumerate(patches, 1):
            f = '%s/%04d.patch' % (PATCH_DIR, i)
            log.append('==== patch %d of %d: %s' % (i, n, fname))
            how, out = self._apply_one(name, f, i, n)
            log.append(out)
            if how is None:
                base = (st.get('base') or '?')[:12]
                lines = _pick(out, r"(FAILED|can't find file|Reversed|"
                                   r'[Cc]onflict|does not apply|patch failed|'
                                   r'error:|corrupt|malformed|Only garbage)', 12)
                summary = ('Patch %d of %d (%s) does not apply to master at '
                           '%s (%s). Tried git am --3way, git apply --3way '
                           'and patch -p1.' % (i, n, fname, base,
                                               st.get('base_date') or '?'))
                if lines:
                    summary += '\n' + '\n'.join(lines)
                summary += ('\nIt may be written for another branch, or for '
                            'an older or newer master. "pgthreads sandbox '
                            'image build --pull" moves the image to the '
                            'newest master.')
                return False, '\n'.join(log), summary
            st['applied'].append({'patch': fname, 'how': how})
            log.append('applied with %s' % how)
        r = self._exec(name, ['git', 'log', '--oneline', '-%d' % n], 60)
        log.append(r.out)
        return True, '\n'.join(log), None

    def _apply_one(self, name, f, i, n):
        out = []
        r = self._exec(name, ['git', 'am', '--3way', f], 300)
        out.append('$ git am --3way\n' + r.out)
        if r.ok:
            return 'git am', '\n'.join(out)
        self._exec(name, ['git', 'am', '--abort'], 60)
        self._exec(name, ['git', 'reset', '-q', '--hard', 'HEAD'], 60)
        r = self._exec(name, ['git', 'apply', '--3way', '--index', f], 300)
        out.append('$ git apply --3way --index\n' + r.out)
        how = 'git apply' if r.ok else None
        if not r.ok:
            self._exec(name, ['git', 'reset', '-q', '--hard', 'HEAD'], 60)
            # a dry run first, so a patch that half applies leaves nothing
            r = self._exec(name, ['patch', '-p1', '--forward', '--batch',
                                  '--dry-run', '-i', f], 300)
            out.append('$ patch -p1 --dry-run\n' + r.out)
            if not r.ok:
                return None, '\n'.join(out)
            r = self._exec(name, ['patch', '-p1', '--forward', '--batch',
                                  '--no-backup-if-mismatch', '-i', f], 300)
            out.append('$ patch -p1\n' + r.out)
            if not r.ok:
                return None, '\n'.join(out)
            how = 'patch -p1'
            self._exec(name, ['git', 'add', '-A'], 120)
        # the subject line came from a mail, so it stays out of argv
        r = self._exec(name, ['git', 'commit', '-q', '--allow-empty', '-m',
                              'pgthreads: patch %d of %d, applied with %s'
                              % (i, n, how)], 120)
        out.append(r.out)
        return how, '\n'.join(out)

    def _refresh(self, st, failed):
        """A new container, on the default network only while it fetches
        master: no patch is in it yet, so nothing from a mail can run while
        it is online.  The patches are copied in after the network is cut
        and that is checked."""
        name = st['name']
        old = st.get('base')
        log = []
        r = self.docker.run(['rm', '-f', name], timeout=120)
        log.append('$ docker rm -f\n' + r.out)
        if not r.ok:
            return False, '\n'.join(log), 'could not remove the first ' \
                'container: %s' % r.out.strip()[-300:]
        ok, out, why = self._start(name, network='bridge')
        log.append('$ docker run --network bridge\n' + out)
        if not ok:
            return False, '\n'.join(log), why
        r = self._exec(name, ['git', 'fetch', '--no-tags', 'origin',
                              'master'], 600)
        log.append('$ git fetch origin master\n' + r.out)
        fetched = r.ok
        if fetched:
            r = self._exec(name, ['git', 'reset', '-q', '--hard',
                                  'FETCH_HEAD'], 120)
            log.append(r.out)
            fetched = r.ok
        # cut the network whatever happened, and check that it is gone
        r = self.docker.run(['network', 'disconnect', '--force', 'bridge',
                             name], timeout=60)
        log.append('$ docker network disconnect bridge\n' + r.out)
        r = self.docker.run(['inspect', '--format',
                             '{{len .NetworkSettings.Networks}}', name],
                            timeout=30)
        if not r.ok or r.out.strip() != '0':
            self.docker.run(['rm', '-f', name], timeout=120)
            return False, '\n'.join(log), (
                'could not take the sandbox off the network (it has %s), '
                'so the patch was not copied in' % (r.out.strip() or '?'))
        log.append('network: none')
        if not fetched:
            return False, '\n'.join(log), (
                'The patch does not apply to master at %s, and fetching the '
                'newest master failed (see the log), so it was not tried '
                'there.\n%s' % ((old or '?')[:12], failed.get('summary', '')))
        r = self._exec(name, ['git', 'log', '-1', '--format=%H %cs'], 60)
        new = r.out.split()[0] if r.ok and r.out.split() else None
        if new and old and new == old:
            return False, '\n'.join(log), (
                'The image already has the newest master, so there is '
                'nothing newer to try.\n' + failed.get('summary', ''))
        r = self._exec(name, ['git', 'rev-list', '--count',
                              '%s..HEAD' % old], 60) if old else None
        st['refreshed_from'] = old
        log.append('master moved from %s to %s%s' % (
            (old or '?')[:12], (new or '?')[:12],
            ', %s commits' % r.out.strip() if r is not None and r.ok
            else ''))
        return True, '\n'.join(log), None

    def _reapply(self, st, patches):
        ok, out, why = self._copy(st['name'], patches)
        if not ok:
            return ok, out, why
        ok, log, why = self._apply(st, patches)
        if not ok:
            why = why.replace('does not apply to master',
                              'does not apply to the newest master either')
            why = why.split('\nIt may be written for')[0] + (
                '\nIt does not apply to the image\'s master either, so it '
                'is most likely for another branch, or it needs a rebase.')
        return ok, out + '\n' + log, why

    def _build(self, name):
        jobs = str(int(self.limits['cpus']) + 1)
        r = self._exec(name, ['ninja', '-C', BUILD, '-j', jobs, 'install'],
                       3600, limit=2000000)
        r.out = _plain(r.out)       # meson asks gcc for colors
        if r.ok:
            return True, r.out, None
        if r.timed_out:
            return False, r.out, 'the build did not finish within an hour'
        lines = _pick(r.out, r'(error:|FAILED:|undefined reference|'
                             r'fatal error|ERROR:)', 20)
        return False, r.out, 'The build failed.\n' + '\n'.join(
            lines or r.out.strip().splitlines()[-15:])

    def _initdb(self, name):
        r = self._exec(name, ['initdb', '-N', '-A', 'trust', '-D', PGDATA],
                       300)
        return r.ok, r.out, None if r.ok else 'initdb failed:\n' + \
            '\n'.join(r.out.strip().splitlines()[-15:])

    def _server(self, name):
        r = self._exec(name, ['pg_ctl', '-D', PGDATA, '-l',
                              PGDATA + '/server.log', '-w', '-t', '120',
                              'start'], 180)
        log = r.out
        if not r.ok:
            t = self._exec(name, ['tail', '-n', '40', PGDATA + '/server.log'],
                           30)
            log += '\n==== server.log\n' + t.out
            return False, log, 'the server did not start:\n' + '\n'.join(
                t.out.strip().splitlines()[-10:])
        r = self._exec(name, ['psql', '-X', '-At', '-c', 'select version()'],
                       60)
        log += '\n' + r.out
        return r.ok, log, None if r.ok else 'psql cannot connect: %s' % \
            r.out.strip()[-300:]

    # ---- after it is made

    def exec(self, name, command, timeout=300, stdin=None, owner_key=None):
        """Run `command` with bash in the sandbox, as the user pg in the
        source tree.  Returns its exit code and output.  It is killed inside
        the container after `timeout` seconds."""
        self._check_name(name)
        if owner_key is not None:
            st = self._load(name)
            if st is None:
                raise NotFound('no sandbox %r' % name)
            self._check_owner(st, owner_key)
        if not isinstance(command, str) or not command.strip():
            raise SandboxError('command is empty')
        try:
            timeout = int(timeout or 300)
        except (TypeError, ValueError):
            raise SandboxError('timeout must be a number of seconds')
        timeout = max(1, min(timeout, MAX_EXEC_TIMEOUT))
        self._need_docker()
        if not self._is_ours(name):
            raise NotFound('no sandbox container %r is running' % name)
        data = None if stdin is None else stdin.encode('utf-8')
        start = self.clock()
        # `timeout` inside the container stops the command there too; the
        # host side gives up a little later, in case docker itself hangs
        r = self._exec(name, ['timeout', '-k', '5', str(timeout), 'bash',
                              '-c', command], timeout + 30, input=data,
                       limit=EXEC_LIMIT)
        timed_out = r.timed_out or r.code == 124
        out = {'exit_code': r.code, 'output': r.out,
               'timed_out': timed_out,
               'seconds': round(self.clock() - start, 1)}
        if r.truncated:
            out['truncated_bytes'] = r.truncated
        if timed_out:
            out['note'] = 'stopped after %d seconds' % timeout
        return out

    def destroy(self, name, owner_key=None):
        self._check_name(name)
        if owner_key is not None:
            st = self._load(name)
            if st is None:
                raise NotFound('no sandbox %r' % name)
            self._check_owner(st, owner_key)
        self._need_docker()
        removed = False
        if self._is_ours(name):
            self._cancel.add(name)
            r = self.docker.run(['rm', '-f', name], timeout=120)
            if not r.ok:
                raise SandboxError('docker rm failed: %s' % r.out.strip())
            removed = True
        had = os.path.exists(self._path(name))
        if not removed and not had:
            raise NotFound('no sandbox %r' % name)
        try:
            os.remove(self._path(name))
        except OSError:
            pass
        logdir = os.path.join(self.dir, name)
        if os.path.isdir(logdir):
            shutil.rmtree(logdir, ignore_errors=True)
        return {'destroyed': name, 'container_removed': removed}

    def overview(self, topic=None, owner_key=None):
        c = self.check()
        out = {'docker': c, 'limits': self.limits}
        if c['ok']:
            out['image'] = self.image_info()
            out['sandboxes'] = self.list(topic, owner_key=owner_key)
        else:
            out['sandboxes'] = []
        return out


class _Stop(Exception):
    pass


# ------------------------------------------------------------ pgthreads glue

_managers = {}
_managers_lock = threading.Lock()


def manager(app):
    """The Sandboxes of an App, made once per data directory."""
    d = app.src.data_dir
    with _managers_lock:
        if d not in _managers:
            _managers[d] = Sandboxes(d)
        return _managers[d]


def set_patches(app, topic, set_id=None):
    """(file name, bytes) of every file of a patch set, and the set's id."""
    ps = app.patchset(topic, set_id)
    s = ps['set']
    out = []
    for rel in s['files']:
        if s.get('origin') == 'local':
            path = app.local.path(topic, s['id'], rel)
        else:
            path = app.src.patch_file(topic, rel)
        with open(path, 'rb') as f:
            out.append((os.path.basename(rel), f.read()))
    return out, s['id']


def create_for(app, topic, set_id=None, wait=False, files=None):
    patches, set_id = set_patches(app, topic, set_id)
    skipped = []
    if files:
        names = [n for n, _ in patches]
        missing = [f for f in files if f not in names]
        if missing:
            raise NotFound('no file %s in set %s; it has: %s' % (
                ', '.join(missing), set_id, ', '.join(names)))
        by = dict(patches)
        patches = [(f, by[f]) for f in files]
    else:
        patches, skipped = order_patches(patches)
    subject = None
    try:
        subject = app.topic(topic).get('subject')
    except Exception:
        pass
    owner_key = app.store.owner_key()
    return manager(app).create(patches, topic=topic, set_id=set_id,
                               subject=subject, wait=wait, skipped=skipped,
                               owner_key=owner_key)


# ---- HTTP, called from server.py; Host and Origin are checked there

def http_get(app, path, q):
    if not sandbox_enabled():
        raise SandboxDisabled('sandbox is disabled on this server')
    m = manager(app)
    owner_key = app.store.owner_key()
    if path == '/api/sandbox':
        return m.overview(q.get('topic'), owner_key=owner_key)
    if path == '/api/sandbox/status':
        return m.status(q.get('name'), owner_key=owner_key)
    raise NotFound('not found')


def http_post(app, path, b):
    if not sandbox_enabled():
        raise SandboxDisabled('sandbox is disabled on this server')
    m = manager(app)
    owner_key = app.store.owner_key()
    if path == '/api/sandbox/create':
        return create_for(app, app.src.resolve(b['topic']), b.get('set'))
    if path == '/api/sandbox/destroy':
        return m.destroy(b.get('name'), owner_key=owner_key)
    if path == '/api/sandbox/image':
        return m.build_image(wait=False, pull=bool(b.get('pull')))
    raise NotFound('not found')


# ---- MCP tools, called from tools.py

def _tool(name, description, props, required=()):
    return {'name': name, 'description': description,
            'inputSchema': {'type': 'object', 'properties': props,
                            'required': list(required)}}


_NAME = {'type': 'string',
         'description': 'Sandbox name from sandbox_create, like '
                        '"pgthreads-sb-1a2b3c".'}

TOOLS = [
    _tool('sandbox_create',
          'Make a Docker sandbox for a patch set: a container where the '
          'patches are applied to PostgreSQL master, built with '
          '--enable-cassert and debug, and a server is running. It takes '
          'seconds when the patch is small. If the patch does not apply to '
          'the master in the image, it fetches the newest master and tries '
          'once more. Returns at once with the '
          'sandbox name; call sandbox_status with wait_seconds to follow it. '
          'The container has no network. Use it to run the regression tests '
          'or the steps of a bug report against the patch.',
          {'topic': {'type': 'string',
                     'description': 'Topic name such as "bug-19780".'},
           'set': {'type': 'string',
                   'description': 'Patch set id such as "v2" or "local-1". '
                                  'Leave out for the newest one.'},
           'files': {'type': 'array', 'items': {'type': 'string'},
                     'description': 'Patch file names of the set to apply, '
                                    'in this order. Leave out to apply the '
                                    'ones for master in their numbered '
                                    'order; files named for a back branch '
                                    '(REL_17 ...) are left out then.'}},
          ['topic']),
    _tool('sandbox_status',
          'State of one sandbox (each step, with the end of its log and why '
          'it failed), or of all of them when name is left out.',
          {'name': _NAME,
           'wait_seconds': {'type': 'integer',
                            'description': 'Wait up to this long (at most '
                                           '120) while it is still being '
                                           'made.'}}),
    _tool('sandbox_exec',
          'Run a bash command in a ready sandbox, as the user that owns the '
          'cluster, in the PostgreSQL source tree (the build is in '
          '/home/pg/build, the server listens on /tmp and psql needs no '
          'arguments). Returns exit code and output. Examples: '
          '"psql -c \'select 1\'", "meson test -C /home/pg/build --suite '
          'setup --suite regress", "git log --oneline -3".',
          {'name': _NAME,
           'command': {'type': 'string', 'description': 'Run with bash -c.'},
           'timeout_seconds': {'type': 'integer',
                               'description': 'Default 300, at most 3600.'},
           'stdin': {'type': 'string',
                     'description': 'Text for the standard input, for '
                                    'example an SQL script for psql.'}},
          ['name', 'command']),
    _tool('sandbox_destroy',
          'Remove a sandbox and its container.',
          {'name': _NAME}, ['name']),
]

TOOL_NAMES = {t['name'] for t in TOOLS}


def call_tool(app, name, a):
    if not sandbox_enabled():
        raise SandboxDisabled('sandbox is disabled on this server')
    m = manager(app)
    owner_key = app.store.owner_key()
    if name == 'sandbox_create':
        st = create_for(app, a['topic'], a.get('set'), files=a.get('files'))
        return {'name': st['name'], 'state': st['state'],
                'patches': st['patches'], 'skipped': st['skipped'],
                'next': 'call sandbox_status with name=%s and wait_seconds='
                        '120 until state is ready or failed' % st['name']}
    if name == 'sandbox_status':
        if a.get('name'):
            wait = min(int(a.get('wait_seconds') or 0), 120)
            return _brief(m.status(a['name'], wait, owner_key=owner_key))
        return [_brief(s) for s in m.list(owner_key=owner_key)]
    if name == 'sandbox_exec':
        return m.exec(a['name'], a['command'], a.get('timeout_seconds') or 300,
                      a.get('stdin'), owner_key=owner_key)
    if name == 'sandbox_destroy':
        return m.destroy(a['name'], owner_key=owner_key)
    raise KeyError(name)


def _brief(st):
    keys = ('name', 'state', 'topic', 'set', 'patches', 'skipped', 'base',
            'base_date',
            'applied', 'error', 'ready_seconds', 'container')
    out = {k: st[k] for k in keys if st.get(k) is not None}
    out['steps'] = []
    for s in st['steps']:
        e = {k: s[k] for k in ('name', 'state', 'seconds', 'summary')
             if s.get(k) is not None}
        if s['state'] in ('failed', 'running'):
            e['log_tail'] = _tail(s.get('log', ''), 3000)
        out['steps'].append(e)
    out['for_a_person'] = st['commands']['psql']
    return out


# ------------------------------------------------------------ command line

def _print_state(st, verbose=False):
    print('%s  %s%s' % (st['name'], st['state'],
                        '  (%s %s)' % (st.get('topic'), st.get('set'))
                        if st.get('topic') else ''))
    for s in st['steps']:
        print('  %-7s %-8s %s' % (s['name'], s['state'],
                                  '%.1fs' % s['seconds']
                                  if 'seconds' in s else ''))
        if s.get('summary'):
            for line in s['summary'].splitlines():
                print('          ' + line)
        if verbose and s['state'] == 'failed' and s.get('log'):
            print(_tail(s['log'], 3000))
    if st.get('error') and st['state'] != 'failed':
        print('  ' + st['error'])
    if st['state'] == 'ready':
        print('  ready in %.1fs' % st.get('ready_seconds', 0))
        print('  psql:  ' + st['commands']['psql'])
        print('  shell: ' + st['commands']['shell'])


def _app(args):
    from .app import App
    from .maillist import ARCHIVES, Fetcher, Lists, MailSource
    fetcher = Fetcher()
    src = Lists([MailSource(args.data_dir, n, None, fetcher=fetcher,
                            offline=args.offline, archive=ARCHIVES[0])
                 for n in args.lists or ['pgsql-bugs', 'pgsql-hackers']])
    return App(src, None)


def main(argv=None, prog='pgthreads sandbox'):
    ap = argparse.ArgumentParser(
        prog=prog, description='Docker sandboxes with a patch applied, '
        'PostgreSQL built and a server running.')
    ap.add_argument('--data-dir', default=os.environ.get('PGTHREADS_DATA',
                                                         '~/.pgthreads'))
    sub = ap.add_subparsers(dest='cmd')
    sub.add_parser('status', help='docker, the image and the sandboxes'
                   ).add_argument('name', nargs='?')
    c = sub.add_parser('create', help='make a sandbox for a patch set or '
                                      'patch files')
    c.add_argument('--topic', help='a topic such as bug-19780')
    c.add_argument('--set', help='patch set id (default: the newest)')
    c.add_argument('--patch', action='append', default=[],
                   help='a patch file; give it again for a series')
    c.add_argument('--list', action='append', dest='lists')
    c.add_argument('--offline', action='store_true',
                   help='do not download patches that are not cached')
    c.add_argument('-v', '--verbose', action='store_true')
    e = sub.add_parser('exec', help='run a command in a sandbox')
    e.add_argument('name')
    e.add_argument('--timeout', type=int, default=300)
    e.add_argument('command', nargs='*',
                   help='the command; put it after -- when it has options')
    for cmd in ('psql', 'shell'):
        sub.add_parser(cmd, help='open %s in a sandbox' % cmd
                       ).add_argument('name')
    d = sub.add_parser('destroy', help='remove sandboxes')
    d.add_argument('name', nargs='?')
    d.add_argument('--all', action='store_true')
    i = sub.add_parser('image', help='build, show or remove the image')
    i.add_argument('action', choices=('build', 'status', 'remove'))
    i.add_argument('--pull', action='store_true',
                   help='build from scratch, with the newest master')
    argv = list(sys.argv[1:] if argv is None else argv)
    after = []
    if '--' in argv:            # everything after -- is the command
        k = argv.index('--')
        argv, after = argv[:k], argv[k + 1:]
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2
    if args.cmd == 'exec':
        args.command = args.command + after
    elif after:
        ap.error('-- is only for exec')
    m = Sandboxes(args.data_dir)
    try:
        return _cli(m, args)
    except Error as e:
        print('pgthreads sandbox: %s' % e, file=sys.stderr)
        return 1


def _cli(m, args):
    if args.cmd == 'status':
        if args.name:
            _print_state(m.status(args.name), verbose=True)
            return 0
        o = m.overview()
        d = o['docker']
        if not d['ok']:
            print('docker: %s\n  %s' % (d['error'], d['hint']))
            return 1
        print('docker: %s%s' % (d['version'], '  DOCKER_HOST=%s' %
                                d['docker_host'] if d.get('docker_host')
                                else ''))
        img = o['image']
        print('image:  %s %s' % (img['name'], '%d MB, built %s' % (
            img['size_mb'], img['created']) if img['present'] else
            'not built ("pgthreads sandbox image build")'))
        for st in o['sandboxes']:
            _print_state(st)
        return 0
    if args.cmd == 'create':
        def on_step(st, s):
            if s is not None and s['state'] != 'running':
                print('  %-7s %s%s' % (s['name'], s['state'],
                                       ' %.1fs' % s['seconds']
                                       if 'seconds' in s else ''))
            elif s is not None:
                print('  %-7s ...' % s['name'])
            sys.stdout.flush()
        if args.patch:
            patches = []
            for p in args.patch:
                with open(p, 'rb') as f:
                    patches.append((os.path.basename(p), f.read()))
            st = m.create(patches, wait=True, on_step=on_step)
        elif args.topic:
            app = _app(args)
            topic = app.src.resolve(args.topic)
            patches, set_id = set_patches(app, topic, args.set)
            patches, skipped = order_patches(patches)
            print('%s %s: %s' % (topic, set_id,
                                 ', '.join(n for n, _ in patches)))
            for n, why in skipped:
                print('  left out %s: %s' % (n, why))
            st = m.create(patches, topic=topic, set_id=set_id, wait=True,
                          on_step=on_step, skipped=skipped)
        else:
            raise Error('give --topic or --patch')
        st = m.status(st['name'])
        _print_state(st, verbose=args.verbose or st['state'] != 'ready')
        return 0 if st['state'] == 'ready' else 1
    if args.cmd == 'exec':
        cmd = args.command
        if not cmd:
            raise Error('give the command after --')
        r = m.exec(args.name, cmd[0] if len(cmd) == 1 else
                   ' '.join(shlex.quote(c) for c in cmd), args.timeout)
        sys.stdout.write(r['output'])
        if r['timed_out']:
            print('pgthreads sandbox: %s' % r['note'], file=sys.stderr)
        return 124 if r['timed_out'] else (r['exit_code'] or 0)
    if args.cmd in ('psql', 'shell'):
        m._check_name(args.name)
        if not m.docker.exe:
            raise Unavailable('docker was not found')
        prog = 'psql' if args.cmd == 'psql' else 'bash'
        os.execv(m.docker.exe, [m.docker.exe, 'exec', '-it', args.name,
                                prog])
    if args.cmd == 'destroy':
        names = [s['name'] for s in m.list()] + sorted(m._containers()) \
            if args.all else [args.name]
        if not names or names == [None]:
            raise Error('give a sandbox name, or --all')
        for n in sorted(set(names)):
            r = m.destroy(n)
            print('destroyed %s%s' % (n, '' if r['container_removed'] else
                                      ' (its container was gone already)'))
        return 0
    if args.cmd == 'image':
        if args.action == 'status':
            m._need_docker()
            print(json.dumps(m.image_info(), indent=1))
            return 0
        if args.action == 'remove':
            print('removed %s' % m.remove_image()['removed'])
            return 0
        print('building %s from %s ...' % (m.image, DOCKERFILE))
        sys.stdout.flush()
        b = m.build_image(wait=True, pull=args.pull)
        if b['state'] != 'ok':
            print(b['log'])
            raise SandboxError('image build failed: %s' % b.get('error'))
        info = m.image_info()
        print('built %s in %.0fs, %d MB' % (m.image, b['seconds'],
                                            info.get('size_mb', 0)))
        return 0
    return 2


if __name__ == '__main__':
    sys.exit(main(prog='python3 -m pgthreads.sandbox'))
