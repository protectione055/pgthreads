"""Command line: `pgthreads serve` for the web UI, `pgthreads mcp` for stdio
MCP."""

import argparse
import logging
import os
import sys

from . import __version__
from .app import App
from .maillist import ARCHIVES, Fetcher, Lists, MailSource
from .patch import Error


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
    s.add_argument('-v', '--verbose', action='store_true',
                   help='log every request')

    m = sub.add_parser('mcp', help='run an MCP server on stdin/stdout; it '
                                   'reads the cache that `serve` keeps')
    common(m)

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
    try:
        new = os.path.expanduser('~/.pgthreads')
        old = os.path.expanduser('~/.pgfix')        # the tool's first name
        if (os.path.expanduser(args.data_dir) == new and
                os.path.isdir(old) and not os.path.exists(new)):
            os.rename(old, new)
            print('pgthreads: moved %s to %s' % (old, new), file=sys.stderr)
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
                 require_auth=not args.no_auth)
    host = '[%s]' % args.host if ':' in args.host else args.host
    print('pgthreads %s' % __version__)
    print('  lists:    %s, read from %s%s' % (
        ', '.join(source.names), source.archive,
        ' (offline)' if args.offline else ''))
    print('  data:     %s' % source.data_dir)
    print('  web UI:   http://%s:%d/' % (host, srv.server_address[1]))
    print('  MCP:      http://%s:%d/mcp' % (host, srv.server_address[1]))
    sys.stdout.flush()
    source.start(max(0.0, args.sync_interval) * 60)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
