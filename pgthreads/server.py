"""HTTP server: the web UI, a JSON API and an MCP endpoint at /mcp."""

import hmac
import html
import json
import logging
import mimetypes
import os
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__, sandbox, tools
from .patch import Error
from .store import SESSION_TTL, StoreError

_LOG = logging.getLogger('pgthreads.server')

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
MAX_POST = 8 * 1024 * 1024
LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}
SESSION_COOKIE = 'pgthreads_session'
DEFAULT_CSP = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; "
    "base-uri 'none'; frame-ancestors 'none'"
)
SOCKET_TIMEOUT = 30
MAX_CONNECTIONS = 64

_PUBLIC_GET = {'/', '/api/auth/me'}
_PUBLIC_POST = {'/api/auth/register', '/api/auth/login', '/api/auth/logout'}


class HttpError(Exception):
    def __init__(self, status, message, extra_headers=None):
        Exception.__init__(self, message)
        self.status = status
        self.extra_headers = extra_headers


class _AuthRateLimiter:
    """In-memory sliding-window rate limiter for login, registration, and
    password changes.  Reserves per-user attempt slots atomically to prevent
    concurrent burst bypasses and bounds memory usage."""

    MAX_KEYS = 4096
    MAX_USER_LEN = 64

    def __init__(self, ip_limit=10, ip_window=60.0,
                 user_fail_limit=5, user_window=300.0,
                 clock=time.monotonic):
        self.ip_limit = ip_limit
        self.ip_window = ip_window
        self.user_fail_limit = user_fail_limit
        self.user_window = user_window
        self._clock = clock
        self._lock = threading.Lock()
        self._ip_hits = {}
        self._user_fails = {}

    @classmethod
    def _norm_user(cls, username):
        if not isinstance(username, str):
            return ''
        key = username.strip().lower()
        if not key or len(key) > cls.MAX_USER_LEN:
            return ''
        return key

    def _prune(self, bucket, window, now):
        cutoff = now - window
        for k in [k for k, ts in bucket.items() if not ts or ts[-1] <= cutoff]:
            del bucket[k]
        while len(bucket) >= self.MAX_KEYS:
            oldest = min(bucket, key=lambda k: bucket[k][-1])
            del bucket[oldest]

    def acquire(self, ip, username=None):
        """Atomically check IP and username limits and reserve a slot.
        Returns retry_after seconds (0 if allowed)."""
        now = self._clock()
        ip_cutoff = now - self.ip_window
        user_key = self._norm_user(username)
        u_cutoff = now - self.user_window
        with self._lock:
            if len(self._ip_hits) >= self.MAX_KEYS:
                self._prune(self._ip_hits, self.ip_window, now)
            hits = [t for t in self._ip_hits.get(ip, ()) if t > ip_cutoff]
            if len(hits) >= self.ip_limit:
                self._ip_hits[ip] = hits
                return max(1, int(self.ip_window - (now - hits[0])) + 1)

            if user_key:
                if len(self._user_fails) >= self.MAX_KEYS:
                    self._prune(self._user_fails, self.user_window, now)
                fails = [t for t in self._user_fails.get(user_key, ())
                         if t > u_cutoff]
                if len(fails) >= self.user_fail_limit:
                    self._user_fails[user_key] = fails
                    return max(1, int(self.user_window - (now - fails[0])) + 1)
                fails.append(now)
                self._user_fails[user_key] = fails

            hits.append(now)
            self._ip_hits[ip] = hits
            return 0

    def clear_user(self, username):
        key = self._norm_user(username)
        if not key:
            return
        with self._lock:
            self._user_fails.pop(key, None)


def _hostname(host_header):
    h = (host_header or '').strip().lower()
    if h.startswith('['):
        return h[1:h.find(']')] if ']' in h else h
    return h.rsplit(':', 1)[0] if ':' in h else h


class Handler(BaseHTTPRequestHandler):
    server_version = 'pgthreads/' + __version__
    protocol_version = 'HTTP/1.1'

    def setup(self):
        self.timeout = self.server.socket_timeout
        BaseHTTPRequestHandler.setup(self)

    def log_message(self, fmt, *args):
        if self.server.verbose:
            BaseHTTPRequestHandler.log_message(self, fmt, *args)

    # ---- plumbing

    def _send(self, status, body, ctype, extra_headers=None):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'same-origin')
        extras = list(extra_headers or ())
        extra_names = {k.lower() for k, _ in extras}
        if 'content-security-policy' not in extra_names:
            self.send_header('Content-Security-Policy', DEFAULT_CSP)
        host = (self.headers.get('Host') or '').strip()
        if (self._scheme(host) == 'https' and
                'strict-transport-security' not in extra_names):
            self.send_header('Strict-Transport-Security',
                             'max-age=31536000; includeSubDomains')
        for k, v in extras:
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, obj, status=200, extra_headers=None):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode('utf-8'),
                   'application/json; charset=utf-8',
                   extra_headers=extra_headers)

    def _scheme(self, host):
        if self.server.trust_proxy:
            proto = (self.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
            if proto in ('http', 'https'):
                return proto
        ref = self.headers.get('Referer') or ''
        if ref:
            parsed = urlsplit(ref)
            if (parsed.scheme in ('http', 'https') and
                    parsed.netloc.lower() == host.lower()):
                return parsed.scheme
        return 'http'

    def _session_token(self):
        raw = self.headers.get('Cookie') or ''
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return None
        m = jar.get(SESSION_COOKIE)
        return m.value if m else None

    def _session_cookie_header(self, token, clear=False):
        host = (self.headers.get('Host') or '127.0.0.1:8765').strip()
        secure = '; Secure' if self._scheme(host) == 'https' else ''
        if clear:
            return ('Set-Cookie',
                    '%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax%s'
                    % (SESSION_COOKIE, secure))
        return ('Set-Cookie',
                '%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s'
                % (SESSION_COOKIE, token, SESSION_TTL, secure))

    def _redirect(self, location):
        self.send_response(302)
        self.send_header('Location', location)
        self.send_header('Content-Length', '0')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()

    def _oauth_page(self, ok, message, title='Email Sign-In',
                    msg_type='pgthreads-mail-auth', provider=''):
        safe_msg = html.escape(message)
        safe_title = html.escape(title)
        payload = (
            json.dumps({'type': msg_type, 'provider': provider,
                        'ok': ok, 'message': message})
            .replace('&', '\\u0026')
            .replace('<', '\\u003c')
            .replace('>', '\\u003e')
            .replace('\u2028', '\\u2028')
            .replace('\u2029', '\\u2029')
        )
        nonce = secrets.token_urlsafe(16)
        csp = (
            "default-src 'none'; style-src 'unsafe-inline'; "
            "script-src 'nonce-%s'; base-uri 'none'; frame-ancestors 'none'"
            % nonce
        )
        page = (
            '<!doctype html><meta charset="utf-8"><title>%s</title>'
            '<style>body{font:14px/1.5 -apple-system,sans-serif;padding:32px;'
            'max-width:520px;margin:auto;color:#1f2328}'
            '.bad{color:#cf222e}</style>'
            '<h3 class="%s">%s</h3><p>%s</p>'
            '<p><a href="/">Return to pgthreads</a></p>'
            '<script nonce="%s">try{if(window.opener){window.opener.postMessage(%s,'
            'window.location.origin);if(%s)setTimeout(()=>window.close(),700);}'
            '}catch(e){}</script>'
            % (safe_title,
               '' if ok else 'bad',
               '%s connected' % safe_title if ok else '%s failed' % safe_title,
               safe_msg, nonce, payload, 'true' if ok else 'false')
        )
        self._send(200 if ok else 400, page.encode('utf-8'),
                   'text/html; charset=utf-8',
                   extra_headers=[('Content-Security-Policy', csp)])

    def _guard(self, write):
        host = self.headers.get('Host', '')
        if _hostname(host) not in self.server.allowed_hosts:
            raise HttpError(403, 'unexpected Host header')
        origin = self.headers.get('Origin')
        if write and origin:
            if urlsplit(origin).netloc.lower() != host.strip().lower():
                raise HttpError(403, 'cross-origin request refused')

    def _is_public(self, path, write):
        if write:
            return path in _PUBLIC_POST
        return path in _PUBLIC_GET or path.startswith('/static/')

    def _body(self):
        ctype = self.headers.get('Content-Type', '')
        if 'application/json' not in ctype.lower():
            raise HttpError(415, 'Content-Type must be application/json')
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            raise HttpError(411, 'Content-Length is required')
        if length < 0 or length > MAX_POST:
            raise HttpError(413, 'request body is too large')
        try:
            return json.loads(self.rfile.read(length).decode('utf-8'))
        except ValueError:
            raise HttpError(400, 'request body is not valid JSON')

    def _run(self, fn, write=False):
        try:
            self._guard(write)
            path = urlsplit(self.path).path
            app = self.server.app
            user = app.session_user(self._session_token())
            self._user = user
            if (self.server.require_auth and not self._is_public(path, write)
                    and user is None):
                raise HttpError(401, 'authentication required')
            uid = user['id'] if user else 0
            with app.as_user(uid):
                fn()
        except HttpError as e:
            self._json({'error': str(e)}, e.status,
                       extra_headers=e.extra_headers)
        except (Error, StoreError) as e:
            self._json({'error': str(e)}, e.status)
        except KeyError as e:
            self._json({'error': 'missing field: %s' % e}, 400)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            _LOG.exception('Unhandled error on %s %s', self.command, self.path)
            self._json({'error': 'internal server error'}, 500)

    # ---- GET

    def do_GET(self):
        self._run(self._get)

    do_HEAD = do_GET

    def _get(self):
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        app = self.server.app
        p = url.path
        if p == '/':
            return self._static('index.html')
        if p.startswith('/static/'):
            return self._static(p[len('/static/'):])
        if p == '/api/auth/me':
            return self._json({
                'auth_required': bool(self.server.require_auth),
                'authenticated': self._user is not None,
                'user': self._user,
                'has_users': app.user_count() > 0,
                'registration_mode': self.server.effective_registration_mode(),
            })
        if p == '/api/config':
            return self._json({'lists': app.src.names,
                               'archive': app.src.archive,
                               'auto_sync': bool(getattr(app.src, 'auto_sync',
                                                         False)),
                               'version': __version__,
                               'auth_required': bool(self.server.require_auth),
                               'user': self._user,
                               'me': app.me(),
                               'mail': app.mail_status(),
                               'outlook': app.outlook_status()})
        if p == '/api/mail/status':
            return self._json(app.mail_status())
        if p == '/api/mail/login':
            provider = (q.get('provider') or '').strip()
            host = (self.headers.get('Host') or '127.0.0.1:8765').strip()
            scheme = self._scheme(host)
            if provider == 'gmail_oauth':
                cb = '/api/mail/gmail/callback'
            elif provider == 'outlook':
                cb = '/api/mail/outlook/callback'
            else:
                raise HttpError(400, 'unsupported OAuth provider')
            redirect_uri = '%s://%s%s' % (scheme, host, cb)
            return self._redirect(app.mail_login_url(provider, redirect_uri))
        if p == '/api/mail/gmail/callback':
            try:
                out = app.mail_finish(
                    'gmail_oauth',
                    code=q.get('code'),
                    state=q.get('state'),
                    error=q.get('error'),
                    error_description=q.get('error_description'),
                )
                em = out['mail'].get('email') or 'your Gmail account'
                return self._oauth_page(
                    True, 'Signed in as %s. You can close this window.' % em,
                    title='Gmail', provider='gmail_oauth')
            except (Error, StoreError) as e:
                return self._oauth_page(False, str(e), title='Gmail',
                                        provider='gmail_oauth')
        if p == '/api/mail/outlook/callback':
            try:
                out = app.mail_finish(
                    'outlook',
                    code=q.get('code'),
                    state=q.get('state'),
                    error=q.get('error'),
                    error_description=q.get('error_description'),
                )
                em = out['mail'].get('email') or 'your Outlook account'
                return self._oauth_page(
                    True, 'Signed in as %s. You can close this window.' % em,
                    title='Outlook', provider='outlook')
            except (Error, StoreError) as e:
                return self._oauth_page(False, str(e), title='Outlook',
                                        provider='outlook')
        if p == '/api/outlook/status':
            return self._json(app.outlook_status())
        if p == '/api/outlook/login':
            host = (self.headers.get('Host') or '127.0.0.1:8765').strip()
            scheme = self._scheme(host)
            redirect_uri = '%s://%s/api/outlook/callback' % (scheme, host)
            return self._redirect(app.outlook_login_url(redirect_uri))
        if p == '/api/outlook/callback':
            try:
                out = app.outlook_finish(
                    code=q.get('code'),
                    state=q.get('state'),
                    error=q.get('error'),
                    error_description=q.get('error_description'),
                )
                em = out['outlook'].get('email') or 'your Outlook account'
                return self._oauth_page(
                    True, 'Signed in as %s. You can close this window.' % em,
                    title='Outlook', msg_type='pgthreads-outlook-auth',
                    provider='outlook')
            except (Error, StoreError) as e:
                return self._oauth_page(
                    False, str(e), title='Outlook',
                    msg_type='pgthreads-outlook-auth', provider='outlook')
        if p == '/api/reply_headers':
            return self._json(app.reply_headers(q['topic'], q.get('mail')))
        if p == '/api/rev':
            return self._json({'rev': app.rev(), 'cf_rev': app.cf.rev(),
                               'sync': app.src.status(),
                               'cf': app.cf.status(),
                               'tab_counts': app.tab_counts(),
                               'version': __version__})
        if p == '/api/topics':
            return self._json(app.topics(q.get('q'), q.get('list'),
                                         pending=True,
                                         mine=q.get('mine') == '1'))
        if p == '/api/search':
            try:
                limit = int(q['limit']) if 'limit' in q else 40
                offset = int(q['offset']) if 'offset' in q else 0
            except ValueError:
                raise HttpError(400, 'limit and offset must be integers')
            return self._json(app.search_archive(q.get('q'), q.get('list'),
                                                 limit, offset))
        if p == '/api/feed':
            try:
                limit = int(q['limit']) if 'limit' in q else 40
                offset = int(q['offset']) if 'offset' in q else 0
            except ValueError:
                raise HttpError(400, 'limit and offset must be integers')
            return self._json(app.feed(
                list_name=q.get('list') or None,
                query=q.get('q') or '',
                patch=q.get('patch') == '1',
                mine=q.get('mine') == '1',
                offset=offset,
                limit=limit))
        if p == '/api/topic':
            return self._json(app.topic(q['name']))
        if p == '/api/activity':
            return self._json(app.activity(q['topic']))
        if p == '/api/patchset':
            return self._json(app.patchset(q['topic'], q.get('set')))
        if p == '/api/compare':
            return self._json(app.compare(q['topic'], q['a'], q['b']))
        if p == '/api/email':
            return self._json(app.email(q['topic'], q.get('set')))
        if p == '/api/source':
            return self._json(app.source_for(q['topic'], q.get('set'),
                                             q['file'], q.get('patch')))
        if p == '/api/source/file':
            return self._json(app.source_file(q['path'], q.get('ref')))
        if p == '/api/source/symbol':
            return self._json(app.symbol(q['name']))
        if p == '/api/source/callers':
            return self._json(app.callers(q['name']))
        if p.startswith('/api/sandbox'):
            return self._json(sandbox.http_get(app, p, q))
        if p == '/mcp':
            raise HttpError(405, 'POST JSON-RPC messages to /mcp')
        raise HttpError(404, 'not found')

    def _static(self, name):
        full = os.path.realpath(os.path.join(STATIC, name))
        if not full.startswith(STATIC + os.sep) or not os.path.isfile(full):
            raise HttpError(404, 'not found')
        ctype = mimetypes.guess_type(full)[0] or 'application/octet-stream'
        if ctype.startswith('text/') or ctype.endswith('javascript'):
            ctype += '; charset=utf-8'
        with open(full, 'rb') as f:
            self._send(200, f.read(), ctype)

    # ---- POST

    def do_POST(self):
        self._run(self._post, write=True)

    def _client_ip(self):
        if self.server.trust_proxy:
            real_ip = (self.headers.get('X-Real-IP') or '').strip()
            if real_ip:
                return real_ip[:64]
            xff = (self.headers.get('X-Forwarded-For') or '').strip()
            if xff:
                hop = xff.split(',')[-1].strip()
                if hop:
                    return hop[:64]
        return self.client_address[0] if self.client_address else 'unknown'

    def _check_auth_rate(self, username=None):
        retry = self.server._auth_limiter.acquire(self._client_ip(), username)
        if retry:
            raise HttpError(
                429, 'too many authentication attempts; please try again later',
                extra_headers=[('Retry-After', str(retry))])

    def _post(self):
        p = urlsplit(self.path).path
        app = self.server.app
        b = self._body()
        if p == '/mcp':
            return self._mcp(b)
        if not isinstance(b, dict):
            raise HttpError(400, 'request body must be a JSON object')
        if p == '/api/auth/register':
            self._check_auth_rate()
            with self.server._reg_lock:
                mode = self.server.effective_registration_mode()
                if mode == 'closed':
                    raise HttpError(403, 'registration is disabled')
                if mode == 'invite':
                    code = b.get('invite_code')
                    if (not isinstance(code, str) or
                            not self.server.invite_code or
                            not hmac.compare_digest(
                                code.strip().encode('utf-8'),
                                self.server.invite_code.encode('utf-8'))):
                        raise HttpError(403, 'invalid invite code')
                first_only = (self.server.registration_mode == 'auto'
                              and not self.server.invite_code)
                out = app.register_user(
                    b.get('username'), b.get('password'),
                    only_if_empty=first_only)
            hdr = self._session_cookie_header(out['token'])
            return self._json({'user': out['user']}, status=201,
                              extra_headers=[hdr])
        if p == '/api/auth/login':
            uname = b.get('username') if isinstance(b.get('username'), str) else ''
            self._check_auth_rate(uname)
            out = app.login_user(b.get('username'), b.get('password'))
            self.server._auth_limiter.clear_user(uname)
            hdr = self._session_cookie_header(out['token'])
            return self._json({'user': out['user']}, extra_headers=[hdr])
        if p == '/api/auth/logout':
            tok = self._session_token()
            if tok:
                app.logout_session(tok)
            hdr = self._session_cookie_header('', clear=True)
            return self._json({'ok': True}, extra_headers=[hdr])
        if p == '/api/auth/logout_all':
            if not self._user:
                raise HttpError(401, 'authentication required')
            app.logout_all_sessions(self._user['id'])
            hdr = self._session_cookie_header('', clear=True)
            return self._json({'ok': True}, extra_headers=[hdr])
        if p == '/api/auth/password':
            if not self._user:
                raise HttpError(401, 'authentication required')
            uname = self._user['username']
            self._check_auth_rate(uname)
            out = app.change_password(
                self._user['id'],
                b.get('current_password'),
                b.get('new_password'))
            self.server._auth_limiter.clear_user(uname)
            hdr = self._session_cookie_header(out['token'])
            return self._json({'user': out['user']}, extra_headers=[hdr])
        if p.startswith('/api/sandbox'):
            return self._json(sandbox.http_post(app, p, b))
        if p == '/api/threads':
            return self._json(app.post_comment(
                b['topic'], b.get('body'), b.get('author'), b.get('set'),
                b.get('patch'), b.get('file'), b.get('side'), b.get('line')))
        if p == '/api/threads/reply':
            return self._json(app.reply(b['thread_id'], b.get('body'),
                                        b.get('author')))
        if p == '/api/threads/resolve':
            return self._json(app.resolve(b['thread_id'],
                                          b.get('resolved', True),
                                          b.get('author')))
        if p == '/api/reviews':
            return self._json(app.post_review(
                b['topic'], b.get('set'), b.get('author'),
                b.get('summary') or '', b.get('comments')))
        if p == '/api/patches':
            return self._json(app.submit_patch(
                b['topic'], b.get('filename'), b.get('patch'),
                b.get('author'), b.get('note') or '', b.get('set')))
        if p == '/api/sync':
            if b.get('topic'):
                app.src.refresh(b['topic'])
                return self._json(app.src.status())
            if b.get('days') is not None:
                app.src.set_days(b['days'], b.get('list'))
            app.src.request_sync(b.get('list'))
            return self._json(app.src.status())
        if p == '/api/open':
            return self._json(app.open_ref(b.get('ref'), b.get('list'),
                                           b.get('pin', True)))
        if p == '/api/cf/lookup':
            return self._json(app.cf_lookup(b['topic']))
        if p == '/api/cf/sync':
            return self._json(app.cf.request_sync(b.get('limit')))
        if p == '/api/mark':
            return self._json(app.set_mark(b['topic'], b.get('mark')))
        if p == '/api/seen':
            return self._json(app.set_seen(b['topic'], b.get('ts')))
        if p == '/api/me':
            return self._json(app.set_me(b.get('email')))
        if p == '/api/email/draft':
            return self._json(app.email_draft(
                b['topic'], b.get('set'), b.get('comment_ids')))
        if p == '/api/email/mark':
            return self._json(app.email_mark(
                b.get('draft_id'), b.get('comment_ids'),
                b.get('sent', True)))
        if p == '/api/email/discard':
            return self._json(app.email_discard(b['draft_id']))
        if p == '/api/email/snippet':
            return self._json(app.email_snippet(
                b['topic'], b.get('set'), b.get('comment_ids')))
        if p == '/api/mail/config':
            return self._json(app.mail_config(
                b.get('provider'),
                client_id=b.get('client_id'),
                client_secret=b.get('client_secret')))
        if p == '/api/mail/gmail/smtp':
            return self._json(app.mail_connect_smtp(
                b.get('email'), b.get('app_password'), b.get('name') or ''))
        if p == '/api/mail/logout':
            return self._json(app.mail_logout())
        if p == '/api/mail/send':
            return self._json(app.mail_send(
                b.get('topic'), b.get('to'), b.get('cc'), b.get('subject'),
                b.get('body'), b.get('in_reply_to'), b.get('references'),
                b.get('comment_ids'), b.get('attachments')))
        if p == '/api/outlook/config':
            return self._json(app.outlook_config(b.get('client_id')))
        if p == '/api/outlook/logout':
            return self._json(app.outlook_logout())
        if p == '/api/outlook/send':
            return self._json(app.outlook_send(
                b.get('topic'), b.get('to'), b.get('cc'), b.get('subject'),
                b.get('body'), b.get('in_reply_to'), b.get('references'),
                b.get('comment_ids'), b.get('attachments')))
        raise HttpError(404, 'not found')

    def _mcp(self, msg):
        app = self.server.app
        if isinstance(msg, list):
            out = [r for r in (tools.handle(app, m) for m in msg) if r]
            out = out or None
        else:
            out = tools.handle(app, msg)
        if out is None:
            self.send_response(202)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        self._json(out)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, app, host='127.0.0.1', port=8765, verbose=False,
                 allow_hosts=(), require_auth=False,
                 registration_mode=None, invite_code=None,
                 trust_proxy=None, socket_timeout=SOCKET_TIMEOUT,
                 max_connections=MAX_CONNECTIONS):
        ThreadingHTTPServer.__init__(self, (host, port), Handler)
        self.app = app
        self.verbose = verbose
        self.require_auth = bool(require_auth)
        if trust_proxy is None:
            tp = os.environ.get('PGTHREADS_TRUST_PROXY', '0').strip().lower()
            trust_proxy = tp in ('1', 'true', 'yes', 'on')
        self.trust_proxy = bool(trust_proxy)
        self.socket_timeout = max(1, int(socket_timeout or SOCKET_TIMEOUT))
        self._conn_sem = threading.BoundedSemaphore(
            max(1, int(max_connections or MAX_CONNECTIONS)))
        mode = (registration_mode if registration_mode is not None
                else os.environ.get('PGTHREADS_REGISTRATION_MODE', 'auto'))
        mode = (mode or 'auto').strip().lower()
        if mode not in ('auto', 'open', 'invite', 'closed'):
            raise ValueError('invalid registration_mode: %r' % (mode,))
        self.registration_mode = mode
        code = (invite_code if invite_code is not None
                else os.environ.get('PGTHREADS_INVITE_CODE', ''))
        self.invite_code = (code or '').strip()
        self._reg_lock = threading.Lock()
        self._auth_limiter = _AuthRateLimiter()
        env_hosts = [
            h.strip().lower()
            for h in os.environ.get('PGTHREADS_ALLOW_HOSTS', '').split(',')
            if h.strip()
        ]
        self.allowed_hosts = (
            set(LOCAL_HOSTS)
            | {h.lower() for h in allow_hosts}
            | set(env_hosts)
        )
        if host not in ('', '0.0.0.0', '::'):
            self.allowed_hosts.add(host.lower())

    def process_request(self, request, client_address):
        if not self._conn_sem.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            ThreadingHTTPServer.process_request(self, request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            ThreadingHTTPServer.process_request_thread(
                self, request, client_address)
        finally:
            self._conn_sem.release()

    def effective_registration_mode(self):
        if self.registration_mode == 'open':
            return 'open'
        if self.registration_mode == 'closed':
            return 'closed'
        if self.registration_mode == 'invite':
            return 'invite' if self.invite_code else 'closed'
        # 'auto': invite if invite_code is set; else allow first user only
        if self.invite_code:
            return 'invite'
        return 'open' if self.app.user_count() == 0 else 'closed'
