"""Personal Outlook.com OAuth 2.0 (PKCE) login and Microsoft Graph MIME sending.

Uses only the Python standard library.  Sends strictly plain-text RFC 5322
messages via Microsoft Graph's MIME endpoint (POST /v1.0/me/sendMail with
Content-Type: text/plain and a base64-encoded MIME payload) so that
In-Reply-To and References headers are preserved for PostgreSQL mailing list
threading without relying on legacy SMTP AUTH.
"""

import base64
import email.policy
import hashlib
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import __version__
from .crypto import decrypt_json, encrypt_json
from .patch import Error

AUTH_URL = 'https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize'
TOKEN_URL = 'https://login.microsoftonline.com/consumers/oauth2/v2.0/token'
GRAPH_ME_URL = 'https://graph.microsoft.com/v1.0/me'
GRAPH_SEND_URL = 'https://graph.microsoft.com/v1.0/me/sendMail'
SCOPES = 'offline_access openid profile email User.Read Mail.Send'

_STATE_TTL = 900
_TIMEOUT = 30
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 3 * 1024 * 1024


def _clean_filename(name):
    base = os.path.basename(str(name or '').replace('\\', '/')).strip()
    base = re.sub(r'[\x00-\x1f\x7f]+', '_', base)
    return base[:180] or 'attachment.bin'


def _guess_mime_type(filename, declared=None):
    low = filename.lower()
    if low.endswith(('.patch', '.diff')):
        return 'text', 'x-patch'
    if low.endswith(('.sql', '.log', '.txt', '.md', '.c', '.h', '.py', '.sh')):
        return 'text', 'plain'
    ct = (declared or '').split(';', 1)[0].strip().lower()
    if '/' in ct and all(re.match(r'^[a-z0-9.+-]+$', p) for p in ct.split('/', 1)):
        return tuple(ct.split('/', 1))
    guessed, _enc = mimetypes.guess_type(filename)
    if guessed and '/' in guessed:
        return tuple(guessed.split('/', 1))
    return 'application', 'octet-stream'


def parse_attachments(raw_list):
    """Validate and decode JSON attachment objects into normalized dicts."""
    if not raw_list:
        return []
    if not isinstance(raw_list, list):
        raise Error('attachments must be a list')
    if len(raw_list) > MAX_ATTACHMENTS:
        raise Error('at most %d attachments per email' % MAX_ATTACHMENTS)
    out = []
    total = 0
    for item in raw_list:
        if not isinstance(item, dict):
            raise Error('each attachment must be an object')
        fname = _clean_filename(item.get('filename') or item.get('name'))
        if isinstance(item.get('data'), (bytes, bytearray)):
            raw = bytes(item['data'])
        else:
            b64 = item.get('data_b64')
            if not isinstance(b64, str):
                raise Error('attachment %r is missing data' % fname)
            try:
                raw = base64.b64decode(b64.encode('ascii'), validate=True)
            except Exception:
                raise Error('attachment %r has invalid base64 data' % fname)
        total += len(raw)
        if total > MAX_ATTACHMENT_BYTES:
            raise Error('attachments exceed the 3 MB total size limit')
        maintype, subtype = _guess_mime_type(fname, item.get('content_type'))
        out.append({
            'filename': fname,
            'maintype': maintype,
            'subtype': subtype,
            'data': raw,
        })
    return out


def _wrap_msgid(mid):
    """Ensure a Message-ID is wrapped in angle brackets."""
    s = (mid or '').strip()
    if not s:
        return ''
    if not s.startswith('<'):
        s = '<' + s
    if not s.endswith('>'):
        s = s + '>'
    return s


def _normalize_addrs(raw):
    """Accept a string or list of address strings; return cleaned address list."""
    if not raw:
        return []
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw if x]
    else:
        raise Error('email addresses must be a string or list')
    out, seen = [], set()
    for name, addr in getaddresses(items):
        addr = addr.strip()
        if not addr or '@' not in addr:
            continue
        low = addr.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(formataddr((name, addr)) if name else addr)
    return out


def reply_headers(msg, lists=(), my_emails=()):
    """Compute Reply-All headers for replying to a cached thread message."""
    mine = {e.strip().lower() for e in (my_emails or ()) if e and e.strip()}
    to_list, cc_list = [], []
    seen = set()

    def add(target, raw_val):
        if not raw_val:
            return
        for name, addr in getaddresses([raw_val]):
            addr = addr.strip()
            if not addr or '@' not in addr:
                continue
            low = addr.lower()
            if low in mine or low in seen:
                continue
            seen.add(low)
            target.append(formataddr((name, addr)) if name else addr)

    add(to_list, msg.get('from', ''))
    add(cc_list, msg.get('to', ''))
    add(cc_list, msg.get('cc', ''))
    for lst in (lists or ()):
        lst = (lst or '').strip()
        if not lst:
            continue
        addr = lst if '@' in lst else '%s@lists.postgresql.org' % lst
        add(cc_list, addr)

    if not to_list and cc_list:
        to_list.append(cc_list.pop(0))

    subj = ' '.join((msg.get('subject') or '').split())
    subj = 'Re: ' + re.sub(r'^(?:re\s*:\s*)+', '', subj, flags=re.I)

    msgid = (msg.get('msgid') or '').strip()
    refs = []
    for r in (msg.get('refs') or ()):
        r = (r or '').strip()
        if r and r != msgid and r not in refs:
            refs.append(r)
    if msgid:
        refs.append(msgid)

    return {
        'to': to_list,
        'cc': cc_list,
        'subject': subj,
        'in_reply_to': msgid,
        'references': refs,
    }


def build_mime(from_addr, from_name, to_addrs, cc_addrs, subject, body,
               in_reply_to=None, references=None, message_id=None,
               attachments=None):
    """Build a strict plain-text RFC 5322 MIME email as CRLF bytes.

    When attachments are provided, builds a multipart/mixed message with a
    plain-text first part followed by the attached files.

    Returns (raw_bytes, message_id).
    """
    from_addr = (from_addr or '').strip()
    if not from_addr or '@' not in from_addr:
        raise Error('valid sender address is required')
    to_clean = _normalize_addrs(to_addrs)
    if not to_clean:
        raise Error('at least one To recipient is required')
    cc_clean = _normalize_addrs(cc_addrs)
    subject = ' '.join((subject or '').split())
    if not subject:
        raise Error('subject is required')
    if not isinstance(body, str) or not body.strip():
        raise Error('message body must not be empty')

    domain = from_addr.split('@', 1)[1]
    msgid = _wrap_msgid(message_id) if message_id else make_msgid(domain=domain)

    msg = EmailMessage()
    msg['From'] = formataddr((from_name, from_addr)) if from_name else from_addr
    msg['To'] = ', '.join(to_clean)
    if cc_clean:
        msg['Cc'] = ', '.join(cc_clean)
    msg['Subject'] = subject
    msg['Date'] = formatdate(localtime=True)
    msg['Message-ID'] = msgid

    irt = _wrap_msgid(in_reply_to)
    if irt:
        msg['In-Reply-To'] = irt

    ref_list = []
    if isinstance(references, str):
        raw_refs = references.split()
    else:
        raw_refs = list(references or ())
    for r in raw_refs:
        w = _wrap_msgid(r)
        if w and w not in ref_list:
            ref_list.append(w)
    if irt and irt not in ref_list:
        ref_list.append(irt)
    if ref_list:
        msg['References'] = ' '.join(ref_list)

    msg['User-Agent'] = 'pgthreads/%s' % __version__
    # Normalize line endings to LF before EmailMessage encodes as SMTP CRLF
    clean_body = body.replace('\r\n', '\n').replace('\r', '\n')
    if not clean_body.endswith('\n'):
        clean_body += '\n'
    msg.set_content(clean_body, subtype='plain', charset='utf-8')
    for att in parse_attachments(attachments):
        msg.add_attachment(
            att['data'],
            maintype=att['maintype'],
            subtype=att['subtype'],
            filename=att['filename'],
        )
    return msg.as_bytes(policy=email.policy.SMTP), msgid


def _decode_jwt_payload(jwt_str):
    """Best-effort decode of a JWT payload without signature verification."""
    try:
        parts = jwt_str.split('.')
        if len(parts) < 2:
            return {}
        pad = '=' * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(parts[1] + pad)
        return json.loads(raw.decode('utf-8'))
    except Exception:
        return {}


def _http_call(url, data=None, headers=None, method=None):
    """Perform an HTTP request and return (status, body_bytes)."""
    req = Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urlopen(req, timeout=_TIMEOUT) as resp:
            return resp.status, resp.read()
    except HTTPError as e:
        raw = e.read()
        detail = raw.decode('utf-8', 'replace').strip()
        try:
            obj = json.loads(detail)
            if isinstance(obj.get('error'), dict):
                err = obj['error']
                detail = '%s: %s' % (err.get('code', 'error'),
                                     err.get('message', detail))
            elif obj.get('error_description'):
                detail = obj['error_description']
            elif obj.get('error'):
                detail = str(obj['error'])
        except ValueError:
            pass
        raise Error('Microsoft API error (%d): %s' % (e.code, detail))
    except URLError as e:
        raise Error('Could not reach Microsoft servers: %s' % e.reason)


class OutlookClient:
    """Manages Outlook personal OAuth 2.0 PKCE credentials and mail sending."""

    def __init__(self, data_dir, store, http_fn=None, now=time.time):
        self.data_dir = data_dir
        self.store = store
        self.token_path = os.path.join(data_dir, 'outlook_token.json')
        self._http = http_fn or _http_call
        self._now = now
        self._lock = threading.Lock()
        self._pending = {}

    def client_id(self):
        return (self.store.setting('outlook_client_id') or
                os.environ.get('PGTHREADS_OUTLOOK_CLIENT_ID') or '').strip()

    def set_client_id(self, cid):
        if cid is None:
            cid = ''
        if not isinstance(cid, str):
            raise Error('client_id must be text')
        cid = cid.strip()
        if cid and not re.match(r'^[0-9a-fA-F-]{8,64}$', cid):
            raise Error('Client ID looks invalid (expected an Azure Application UUID)')
        self.store.set_settings({'outlook_client_id': cid})
        return self.status()

    def _owner_key(self, uid=None):
        return self.store.owner_key(uid)

    def _token_path(self, uid=None):
        key = self._owner_key(uid)
        if key == '0':
            return self.token_path
        return os.path.join(
            self.data_dir, 'mail_tokens', 'outlook_user_%s.json' % key)

    def _load_token(self, uid=None):
        try:
            with open(self._token_path(uid), 'r', encoding='utf-8') as f:
                data = decrypt_json(f.read())
            return data if isinstance(data, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return None

    def _save_token(self, data, uid=None):
        path = self._token_path(uid)
        parent = os.path.dirname(path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if os.path.basename(parent) == 'mail_tokens':
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        serialized = encrypt_json(data)
        tmp = path + '.tmp.%d' % os.getpid()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(serialized)
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def status(self):
        cid = self.client_id()
        tok = self._load_token()
        signed_in = bool(tok and (tok.get('access_token') or tok.get('refresh_token')))
        return {
            'configured': bool(cid),
            'client_id': cid,
            'signed_in': signed_in,
            'email': tok.get('email', '') if signed_in else '',
            'name': tok.get('name', '') if signed_in else '',
        }

    def logout(self):
        try:
            os.unlink(self._token_path())
        except FileNotFoundError:
            pass
        return self.status()

    def start_auth(self, redirect_uri):
        cid = self.client_id()
        if not cid:
            raise Error('Configure your Microsoft App Client ID first.')
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode('ascii')).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
        now = self._now()
        with self._lock:
            # Drop expired pending flows
            for k in [k for k, v in self._pending.items()
                      if now - v['at'] > _STATE_TTL]:
                del self._pending[k]
            self._pending[state] = {
                'owner_key': self._owner_key(),
                'verifier': verifier,
                'redirect_uri': redirect_uri,
                'at': now,
            }
        params = urlencode({
            'client_id': cid,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'response_mode': 'query',
            'scope': SCOPES,
            'state': state,
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
            'prompt': 'select_account',
        })
        return AUTH_URL + '?' + params

    def finish_auth(self, code=None, state=None, error=None,
                    error_description=None):
        if error:
            msg = error_description or error
            raise Error('Outlook sign-in failed: %s' % msg)
        if not code or not state:
            raise Error('Missing authorization code or state')
        with self._lock:
            flow = self._pending.pop(state, None)
        if (not flow or self._now() - flow['at'] > _STATE_TTL or
                flow.get('owner_key', '0') != self._owner_key()):
            raise Error('Outlook sign-in session expired; please try again.')
        cid = self.client_id()
        if not cid:
            raise Error('Outlook Client ID is not configured.')

        form = urlencode({
            'client_id': cid,
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': flow['redirect_uri'],
            'code_verifier': flow['verifier'],
            'scope': SCOPES,
        }).encode('utf-8')
        _status, raw = self._http(
            TOKEN_URL, data=form,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            method='POST')
        tok = json.loads(raw.decode('utf-8'))
        access = tok.get('access_token')
        if not access:
            raise Error('Microsoft did not return an access token')

        email_addr, display_name = self._fetch_profile(access, tok.get('id_token'))
        saved = {
            'access_token': access,
            'refresh_token': tok.get('refresh_token', ''),
            'expires_at': self._now() + int(tok.get('expires_in', 3600)),
            'scope': tok.get('scope', SCOPES),
            'email': email_addr,
            'name': display_name,
        }
        self._save_token(saved)
        return self.status()

    def _fetch_profile(self, access_token, id_token=None):
        email_addr, display_name = '', ''
        try:
            _st, raw = self._http(
                GRAPH_ME_URL,
                headers={'Authorization': 'Bearer ' + access_token},
                method='GET')
            prof = json.loads(raw.decode('utf-8'))
            email_addr = (prof.get('mail') or
                          prof.get('userPrincipalName') or '').strip()
            display_name = (prof.get('displayName') or '').strip()
        except Error:
            pass
        if (not email_addr or not display_name) and id_token:
            claims = _decode_jwt_payload(id_token)
            if not email_addr:
                email_addr = (claims.get('email') or
                              claims.get('preferred_username') or '').strip()
            if not display_name:
                display_name = (claims.get('name') or '').strip()
        return email_addr, display_name

    def _ensure_token(self):
        with self._lock:
            tok = self._load_token()
            if not tok or not (tok.get('access_token') or tok.get('refresh_token')):
                raise Error('Not signed in to Outlook. Sign in from the top right first.')
            if tok.get('access_token') and self._now() < float(tok.get('expires_at', 0)) - 90:
                return tok
            refresh = tok.get('refresh_token')
            if not refresh:
                raise Error('Outlook session expired. Please sign in again.')
            cid = self.client_id()
            if not cid:
                raise Error('Outlook Client ID is not configured.')
            form = urlencode({
                'client_id': cid,
                'grant_type': 'refresh_token',
                'refresh_token': refresh,
                'scope': SCOPES,
            }).encode('utf-8')
            _st, raw = self._http(
                TOKEN_URL, data=form,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                method='POST')
            new_tok = json.loads(raw.decode('utf-8'))
            access = new_tok.get('access_token')
            if not access:
                raise Error('Failed to refresh Outlook access token; please sign in again.')
            tok['access_token'] = access
            if new_tok.get('refresh_token'):
                tok['refresh_token'] = new_tok['refresh_token']
            tok['expires_at'] = self._now() + int(new_tok.get('expires_in', 3600))
            if not tok.get('email'):
                em, nm = self._fetch_profile(access, new_tok.get('id_token'))
                if em:
                    tok['email'] = em
                if nm:
                    tok['name'] = nm
            self._save_token(tok)
            return tok

    def send_mail(self, to_addrs, cc_addrs, subject, body,
                  in_reply_to=None, references=None, from_name=None,
                  attachments=None):
        """Send a plain-text RFC 5322 email via Microsoft Graph MIME endpoint."""
        tok = self._ensure_token()
        from_addr = (tok.get('email') or '').strip()
        if not from_addr:
            raise Error('Outlook account email is unknown; please sign in again.')
        sender_name = (from_name or tok.get('name') or '').strip()
        parsed_atts = parse_attachments(attachments)
        raw_mime, msgid = build_mime(
            from_addr=from_addr,
            from_name=sender_name,
            to_addrs=to_addrs,
            cc_addrs=cc_addrs,
            subject=subject,
            body=body,
            in_reply_to=in_reply_to,
            references=references,
            attachments=parsed_atts,
        )
        b64 = base64.b64encode(raw_mime)
        self._http(
            GRAPH_SEND_URL,
            data=b64,
            headers={
                'Authorization': 'Bearer ' + tok['access_token'],
                'Content-Type': 'text/plain',
            },
            method='POST',
        )
        return {
            'message_id': msgid,
            'from': from_addr,
            'to': _normalize_addrs(to_addrs),
            'cc': _normalize_addrs(cc_addrs),
            'subject': ' '.join((subject or '').split()),
            'attachments': [a['filename'] for a in parsed_atts],
        }
