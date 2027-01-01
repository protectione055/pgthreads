"""Command line: `pgthreads serve` for the web UI, `pgthreads mcp` for stdio
MCP."""

import argparse
import getpass
import logging
import os
import sys
import time

from . import __version__
from .app import App, resolve_db_path
from .maillist import ARCHIVES, Fetcher, Lists, MailSource
from .patch import Error


def _migrate_legacy_data_dir(data_dir):
    new = os.path.expanduser('~/.pgthreads')
    old = os.path.expanduser('~/.pgfix')        # the tool's first name
    if (os.path.expanduser(data_dir) == new and
            os.path.isdir(old) and not os.path.exists(new)):
        os.rename(old, new)
        print('pgthreads: moved %s to %s' % (old, new), file=sys.stderr)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog='pgthreads',
        description='Read the pgsql-bugs mailing list like a bug tracker and '
                    'review the patches posted there, with your agents.')
    ap.add_argument('--version', action='version', version=__version__)
    sub = ap.add_subparsers(dest='cmd')

    def common(p):
        p.add_argument('--data-dir',
                       default=os.environ.get('PGTHREADS_DATA',
                                              '~/.pgthreads'),
                       help='cache of the mailing list, local patches and '
                            'comments (default: $PGTHREADS_DATA or '
                            '~/.pgthreads)')
        p.add_argument('--list', action='append', dest='lists',
                       help='a PostgreSQL list to read; give it again for '
                            'more (default: pgsql-bugs and pgsql-hackers)')
        p.add_argument('--days', type=int, default=None,
                       help='show threads with mail in the last N days '
                            '(default: what "Load more" last set, or 30 for '
                            'pgsql-bugs and 7 for other lists)')
        p.add_argument('--source', choices=ARCHIVES, default=ARCHIVES[0],
                       help='the archive to read the lists from '
                            '(default: %s)' % ARCHIVES[0])
        p.add_argument('--offline', action='store_true',
                       help='contact nobody, show the cache only')
        p.add_argument('--repo', default=os.environ.get('PGTHREADS_REPO'),
                       help='a local clone of the PostgreSQL source, to read '
                            'files from it instead of fetching them '
                            '(optional)')
        p.add_argument('--db', default=os.environ.get('PGTHREADS_DB'),
                       help='comment database (default: '
                            '<data dir>/pgthreads.db)')

    s = sub.add_parser('serve', help='run the web UI, HTTP API and /mcp')
    common(s)
    s.add_argument('--sync-interval', type=float, default=15,
                   help='sync at start and then every N minutes (default: 15; '
                        '0 syncs only when you click Sync)')
    s.add_argument('--host', default='127.0.0.1')
    s.add_argument('-p', '--port', type=int, default=8765)
    s.add_argument('--allow-host', action='append', default=[],
                   help='extra Host header name to accept')
    s.add_argument('--no-auth', action='store_true',
                   help='disable built-in user login (local single-user mode)')
    s.add_argument('--registration-mode',
                   choices=('auto', 'open', 'invite', 'closed'),
                   default=None,
                   help='account registration policy: auto (invite if '
                        'invite-code is set, else first user only), invite, '
                        'closed, or open (env: PGTHREADS_REGISTRATION_MODE)')
    s.add_argument('--invite-code', default=None,
                   help='invite code required for web registration '
                        '(env: PGTHREADS_INVITE_CODE)')
    s.add_argument('--trust-proxy', action='store_true', default=None,
                   help='trust X-Forwarded-Proto and X-Real-IP/X-Forwarded-For '
                        'from a reverse proxy (env: PGTHREADS_TRUST_PROXY=1)')
    s.add_argument('-v', '--verbose', action='store_true',
                   help='log every request')

    m = sub.add_parser('mcp', help='run an MCP server on stdin/stdout; it '
                                   'reads the cache that `serve` keeps')
    common(m)

    u = sub.add_parser('user', help='manage local user accounts')
    u.add_argument('--data-dir',
                   default=os.environ.get('PGTHREADS_DATA', '~/.pgthreads'))
    u.add_argument('--db', default=os.environ.get('PGTHREADS_DB'))
    usub = u.add_subparsers(dest='user_cmd')
    u_add = usub.add_parser('add', help='create a new user account')
    u_add.add_argument('username')
    u_add.add_argument('--password-stdin', action='store_true',
                       help='read password from standard input')
    u_pw = usub.add_parser('passwd', help='change password and revoke sessions')
    u_pw.add_argument('username')
    u_pw.add_argument('--password-stdin', action='store_true',
                      help='read new password from standard input')
    usub.add_parser('list', help='list user accounts')

    sub.add_parser('sandbox', help='Docker sandboxes with a patch applied, '
                                   'built and running; see '
                                   '"pgthreads sandbox -h"')
    rest = list(sys.argv[1:] if argv is None else argv)
    if rest[:1] == ['sandbox']:
        from .sandbox import main as sandbox_main
        return sandbox_main(rest[1:])

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2
    if args.cmd == 'user':
        return _user_cli(args)
    try:
        _migrate_legacy_data_dir(args.data_dir)
        fetcher = Fetcher()         # one, so that the pace is kept overall
        source = Lists([
            MailSource(args.data_dir, name, args.days, fetcher=fetcher,
                       offline=args.offline, archive=args.source)
            for name in args.lists or ['pgsql-bugs', 'pgsql-hackers']])
        app = App(source, args.db, args.repo)
    except Error as e:
        print('pgthreads: %s' % e, file=sys.stderr)
        return 1

    if args.cmd == 'mcp':
        from .tools import serve_stdio
        serve_stdio(app)
        return 0

    from .server import Server
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(name)s: %(message)s',
                        stream=sys.stderr)
    if args.no_auth and args.host not in ('127.0.0.1', 'localhost', '::1'):
        print('pgthreads: warning: --no-auth is enabled on %s:%d. Anyone who '
              'can reach it can read everything here and post comments.' % (
                  args.host, args.port), file=sys.stderr)
    srv = Server(app, args.host, args.port, args.verbose, args.allow_host,
                 require_auth=not args.no_auth,
                 registration_mode=args.registration_mode,
                 invite_code=args.invite_code,
                 trust_proxy=args.trust_proxy)
    host = '[%s]' % args.host if ':' in args.host else args.host
    print('pgthreads %s' % __version__)
    print('  lists:    %s, read from %s%s' % (
        ', '.join(source.names), source.archive,
        ' (offline)' if args.offline else ''))
    print('  data:     %s' % source.data_dir)
    if not args.no_auth:
        print('  register: %s' % srv.effective_registration_mode())
    print('  web UI:   http://%s:%d/' % (host, srv.server_address[1]))
    print('  MCP:      http://%s:%d/mcp' % (host, srv.server_address[1]))
    sys.stdout.flush()
    source.start(max(0.0, args.sync_interval) * 60)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def _read_password(prompt, from_stdin=False):
    if from_stdin:
        return sys.stdin.readline().rstrip('\r\n')
    pw1 = getpass.getpass(prompt)
    pw2 = getpass.getpass('Confirm password: ')
    if pw1 != pw2:
        raise Error('passwords do not match')
    return pw1


def _user_cli(args):
    from .store import Store, StoreError
    if not args.user_cmd:
        print('usage: pgthreads user {add,passwd,list}', file=sys.stderr)
        return 2
    _migrate_legacy_data_dir(args.data_dir)
    data_dir = os.path.expanduser(args.data_dir)
    db_path = resolve_db_path(data_dir, args.db)
    store = Store(db_path)
    try:
        if args.user_cmd == 'list':
            users = store.list_users()
            if not users:
                print('No users.')
                return 0
            for u in users:
                ts = time.strftime('%Y-%m-%d %H:%M UTC',
                                   time.gmtime(u['created_at']))
                print('%d\t%s\t%s' % (u['id'], u['username'], ts))
            return 0
        if args.user_cmd == 'add':
            pw = _read_password('Password: ', args.password_stdin)
            u = store.register_user(args.username, pw)
            print('Created user %s (id=%d)' % (u['username'], u['id']))
            return 0
        if args.user_cmd == 'passwd':
            pw = _read_password('New password: ', args.password_stdin)
            u = store.set_user_password(args.username, pw)
            print('Updated password for %s (all sessions revoked)'
                  % u['username'])
            return 0
    except (Error, StoreError) as e:
        print('pgthreads user: %s' % e, file=sys.stderr)
        return 1
    return 2


if __name__ == '__main__':
    sys.exit(main())
