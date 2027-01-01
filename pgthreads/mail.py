"""Multi-provider mail sending per user: Gmail (OAuth 2.0 API & SMTP App Password)
and personal Outlook (OAuth 2.0 PKCE + Microsoft Graph MIME).

Uses only the Python standard library.  Each user has at most one active
sending account at a time, stored in <data_dir>/mail_tokens/user_<id>.json
(mode 0600).  All providers send strictly plain-text RFC 5322 MIME messages so
that In-Reply-To and References headers are preserved for PostgreSQL mailing
list threading.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import smtplib
import ssl
import threading
import time
from email.utils import getaddresses
from urllib.parse import urlencode

from .crypto import decrypt_json, decrypt_text, encrypt_json, encrypt_text
from .outlook import (AUTH_URL as OUTLOOK_AUTH_URL,
                      GRAPH_ME_URL as OUTLOOK_ME_URL,
                      GRAPH_SEND_URL as OUTLOOK_SEND_URL,
                      SCOPES as OUTLOOK_SCOPES,
                      TOKEN_URL as OUTLOOK_TOKEN_URL,
                      _decode_jwt_payload, _http_call, _normalize_addrs,
                      build_mime, parse_attachments)
from .patch import Error

GMAIL_AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
GMAIL_TOKEN_URL = 'https://oauth2.googleapis.com/token'
GMAIL_USERINFO_URL = 'https://www.googleapis.com/oauth2/v3/userinfo'
GMAIL_SEND_URL = 'https://gmail.googleapis.com/gmail/v1/users/me/messages/send'
GMAIL_SCOPES = 'openid email profile https://www.googleapis.com/auth/gmail.send'
GMAIL_SMTP_HOST = 'smtp.gmail.com'

PROVIDER_LABELS = {
    'gmail_oauth': 'Gmail (OAuth)',
    'gmail_smtp': 'Gmail (SMTP)',
    'outlook': 'Outlook',
}

_STATE_TTL = 900
_SMTP_TIMEOUT = 15
_EMAIL_RE = re.compile(r'^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$')


def _default_smtp_connect(host, port, use_ssl):
    ctx = ssl.create_default_context()
    if use_ssl:
        return smtplib.SMTP_SSL(host, port, timeout=_SMTP_TIMEOUT, context=ctx)
    srv = smtplib.SMTP(host, port, timeout=_SMTP_TIMEOUT)
    srv.ehlo()
    srv.starttls(context=ctx)
    srv.ehlo()
    return srv


class MailManager:
    """Manages per-user mail provider configs, credentials, and sending."""

    def __init__(self, data_dir, store, http_fn=None, smtp_fn=None,
                 now=time.time):
        self.data_dir = data_dir
        self.store = store
        self._http = http_fn or _http_call
        self._smtp = smtp_fn or _default_smtp_connect
        self._now = now
        self._lock = threading.Lock()
        self._pending = {}

    # ---- per-user token storage

    def _uid(self):
        return self.store.current_user_id()

    def _token_path(self, uid=None):
        if uid is None:
            uid = self._uid()
        return os.path.join(self.data_dir, 'mail_tokens', 'user_%d.json' % uid)

    def _legacy_outlook_path(self):
        return os.path.join(self.data_dir, 'outlook_token.json')

    def _load_token(self, uid=None):
        if uid is None:
            uid = self._uid()
        path = self._token_path(uid)
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = decrypt_json(f.read())
            if isinstance(data, dict):
                if 'provider' not in data and (data.get('access_token') or
                                               data.get('refresh_token')):
                    data['provider'] = 'outlook'
                return data
        except (FileNotFoundError, OSError, ValueError):
            pass
        # Only local --no-auth mode (uid 0) reads legacy outlook_token.json
        if uid == 0:
            leg = self._legacy_outlook_path()
            try:
                with open(leg, 'r', encoding='utf-8') as f:
                    data = decrypt_json(f.read())
                if isinstance(data, dict) and (data.get('access_token') or
                                               data.get('refresh_token')):
                    data.setdefault('provider', 'outlook')
                    return data
            except (FileNotFoundError, OSError, ValueError):
                pass
        return None

    def _save_token(self, data, uid=None):
        if uid is None:
            uid = self._uid()
        path = self._token_path(uid)
        parent = os.path.dirname(path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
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

    def _delete_token(self, uid=None):
        if uid is None:
            uid = self._uid()
        for p in (self._token_path(uid),
                  self._legacy_outlook_path() if uid == 0 else None):
            if p:
                try:
                    os.unlink(p)
                except FileNotFoundError:
                    pass

    # ---- provider configuration (per user)

    def outlook_client_id(self):
        return (self.store.setting('outlook_client_id') or
                os.environ.get('PGTHREADS_OUTLOOK_CLIENT_ID') or '').strip()

    def gmail_client_id(self):
        return (self.store.setting('gmail_client_id') or
                os.environ.get('PGTHREADS_GMAIL_CLIENT_ID') or '').strip()

    def gmail_client_secret(self):
        raw = (self.store.setting('gmail_client_secret') or '').strip()
        if raw:
            return decrypt_text(raw).strip()
        return (os.environ.get('PGTHREADS_GMAIL_CLIENT_SECRET') or '').strip()

    def set_config(self, provider, client_id=None, client_secret=None):
        if provider == 'outlook':
            cid = '' if client_id is None else client_id
            if not isinstance(cid, str):
                raise Error('client_id must be text')
            cid = cid.strip()
            if cid and not re.match(r'^[0-9a-fA-F-]{8,64}$', cid):
                raise Error(
                    'Client ID looks invalid (expected an Azure Application UUID)')
            self.store.set_settings({'outlook_client_id': cid})
            return self.status()
        if provider == 'gmail_oauth':
            updates = {}
            if client_id is not None:
                if not isinstance(client_id, str):
                    raise Error('client_id must be text')
                cid = client_id.strip()
                if cid and (len(cid) < 10 or ' ' in cid):
                    raise Error('Google Client ID looks invalid')
                updates['gmail_client_id'] = cid
            if client_secret is not None:
                if not isinstance(client_secret, str):
                    raise Error('client_secret must be text')
                sec = client_secret.strip()
                # Preserve existing secret if UI sent empty string while updating only ID
                if sec:
                    updates['gmail_client_secret'] = encrypt_text(sec)
            if updates:
                self.store.set_settings(updates)
            return self.status()
        raise Error('unsupported mail provider: %r' % (provider,))

    def status(self):
        tok = self._load_token()
        provider = (tok.get('provider') or '') if tok else ''
        signed_in = False
        if tok and provider in ('outlook', 'gmail_oauth'):
            signed_in = bool(tok.get('access_token') or tok.get('refresh_token'))
        elif tok and provider == 'gmail_smtp':
            signed_in = bool(tok.get('email') and tok.get('app_password'))
        ocid = self.outlook_client_id()
        gcid = self.gmail_client_id()
        gsec = self.gmail_client_secret()
        return {
            'signed_in': signed_in,
            'provider': provider if signed_in else '',
            'provider_label': PROVIDER_LABELS.get(provider, '') if signed_in else '',
            'email': (tok.get('email') or '') if signed_in else '',
            'name': (tok.get('name') or '') if signed_in else '',
            'configs': {
                'outlook': {
                    'configured': bool(ocid),
                    'client_id': ocid,
                },
                'gmail_oauth': {
                    'configured': bool(gcid and gsec),
                    'client_id': gcid,
                    'has_secret': bool(gsec),
                },
                'gmail_smtp': {
                    'configured': True,
                },
            },
        }

    def outlook_compat_status(self):
        st = self.status()
        is_ol = st['signed_in'] and st['provider'] == 'outlook'
        return {
            'configured': st['configs']['outlook']['configured'],
            'client_id': st['configs']['outlook']['client_id'],
            'signed_in': is_ol,
            'email': st['email'] if is_ol else '',
            'name': st['name'] if is_ol else '',
        }

    def logout(self):
        self._delete_token()
        return self.status()

    # ---- OAuth 2.0 (Gmail & Outlook)

    def start_auth(self, provider, redirect_uri):
        if provider == 'outlook':
            cid = self.outlook_client_id()
            if not cid:
                raise Error('Configure your Microsoft App Client ID first.')
            auth_url = OUTLOOK_AUTH_URL
            scopes = OUTLOOK_SCOPES
            extra = {'prompt': 'select_account', 'response_mode': 'query'}
        elif provider == 'gmail_oauth':
            cid = self.gmail_client_id()
            sec = self.gmail_client_secret()
            if not cid or not sec:
                raise Error('Configure your Google OAuth Client ID and Client Secret first.')
            auth_url = GMAIL_AUTH_URL
            scopes = GMAIL_SCOPES
            extra = {'access_type': 'offline', 'prompt': 'consent select_account'}
        else:
            raise Error('OAuth is not supported for provider: %r' % (provider,))

        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode('ascii')).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
        now = self._now()
        uid = self._uid()
        with self._lock:
            for k in [k for k, v in self._pending.items()
                      if now - v['at'] > _STATE_TTL]:
                del self._pending[k]
            self._pending[state] = {
                'provider': provider,
                'user_id': uid,
                'verifier': verifier,
                'redirect_uri': redirect_uri,
                'at': now,
            }
        params = {
            'client_id': cid,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': scopes,
            'state': state,
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
        }
        params.update(extra)
        return auth_url + '?' + urlencode(params)

    def finish_auth(self, provider, code=None, state=None, error=None,
                    error_description=None):
        label = PROVIDER_LABELS.get(provider, provider)
        if error:
            msg = error_description or error
            raise Error('%s sign-in failed: %s' % (label, msg))
        if not code or not state:
            raise Error('Missing authorization code or state')
        with self._lock:
            flow = self._pending.pop(state, None)
        if (not flow or self._now() - flow['at'] > _STATE_TTL or
                flow['provider'] != provider or
                flow['user_id'] != self._uid()):
            raise Error('%s sign-in session expired; please try again.' % label)

        if provider == 'outlook':
            cid = self.outlook_client_id()
            if not cid:
                raise Error('Outlook Client ID is not configured.')
            form = urlencode({
                'client_id': cid,
                'grant_type': 'authorization_code',
                'code': code,
                'redirect_uri': flow['redirect_uri'],
                'code_verifier': flow['verifier'],
                'scope': OUTLOOK_SCOPES,
            }).encode('utf-8')
            _st, raw = self._http(
                OUTLOOK_TOKEN_URL, data=form,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                method='POST')
            tok = json.loads(raw.decode('utf-8'))
            access = tok.get('access_token')
            if not access:
                raise Error('Microsoft did not return an access token')
            email_addr, display_name = self._fetch_outlook_profile(
                access, tok.get('id_token'))
            saved = {
                'provider': 'outlook',
                'access_token': access,
                'refresh_token': tok.get('refresh_token', ''),
                'expires_at': self._now() + int(tok.get('expires_in', 3600)),
                'scope': tok.get('scope', OUTLOOK_SCOPES),
                'email': email_addr,
                'name': display_name,
            }
            self._save_token(saved)
            return self.status()

        if provider == 'gmail_oauth':
            cid = self.gmail_client_id()
            sec = self.gmail_client_secret()
            if not cid or not sec:
                raise Error('Gmail OAuth Client ID and Client Secret are not configured.')
            form = urlencode({
                'client_id': cid,
                'client_secret': sec,
                'grant_type': 'authorization_code',
                'code': code,
                'redirect_uri': flow['redirect_uri'],
                'code_verifier': flow['verifier'],
            }).encode('utf-8')
            _st, raw = self._http(
                GMAIL_TOKEN_URL, data=form,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                method='POST')
            tok = json.loads(raw.decode('utf-8'))
            access = tok.get('access_token')
            if not access:
                raise Error('Google did not return an access token')
            email_addr, display_name = self._fetch_gmail_profile(
                access, tok.get('id_token'))
            saved = {
                'provider': 'gmail_oauth',
                'access_token': access,
                'refresh_token': tok.get('refresh_token', ''),
                'expires_at': self._now() + int(tok.get('expires_in', 3600)),
                'scope': tok.get('scope', GMAIL_SCOPES),
                'email': email_addr,
                'name': display_name,
            }
            self._save_token(saved)
            return self.status()

        raise Error('unsupported provider: %r' % (provider,))

    def _fetch_outlook_profile(self, access_token, id_token=None):
        email_addr, display_name = '', ''
        try:
            _st, raw = self._http(
                OUTLOOK_ME_URL,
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

    def _fetch_gmail_profile(self, access_token, id_token=None):
        email_addr, display_name = '', ''
        try:
            _st, raw = self._http(
                GMAIL_USERINFO_URL,
                headers={'Authorization': 'Bearer ' + access_token},
                method='GET')
            prof = json.loads(raw.decode('utf-8'))
            email_addr = (prof.get('email') or '').strip()
            display_name = (prof.get('name') or '').strip()
        except Error:
            pass
        if (not email_addr or not display_name) and id_token:
            claims = _decode_jwt_payload(id_token)
            if not email_addr:
                email_addr = (claims.get('email') or '').strip()
            if not display_name:
                display_name = (claims.get('name') or '').strip()
        return email_addr, display_name

    # ---- Gmail SMTP (App Password)

    def connect_gmail_smtp(self, email_addr, app_password, display_name=''):
        if not isinstance(email_addr, str) or not isinstance(app_password, str):
            raise Error('email and app_password must be text')
        email_addr = email_addr.strip().lower()
        if not _EMAIL_RE.match(email_addr):
            raise Error('Enter a valid Gmail address')
        pw = re.sub(r'\s+', '', app_password)
        if len(pw) < 8:
            raise Error('Enter your 16-character Google App Password')
        display_name = (display_name or '').strip()[:80]

        port = self._verify_gmail_smtp(email_addr, pw)
        saved = {
            'provider': 'gmail_smtp',
            'email': email_addr,
            'name': display_name,
            'app_password': pw,
            'smtp_host': GMAIL_SMTP_HOST,
            'smtp_port': port,
        }
        self._save_token(saved)
        return self.status()

    def _verify_gmail_smtp(self, email_addr, pw):
        last_err = None
        for port, use_ssl in ((465, True), (587, False)):
            srv = None
            try:
                srv = self._smtp(GMAIL_SMTP_HOST, port, use_ssl)
                srv.login(email_addr, pw)
                return port
            except smtplib.SMTPAuthenticationError as e:
                raise Error(
                    'Gmail rejected the email or App Password. '
                    'Make sure 2-Step Verification is enabled and you are '
                    'using a Google App Password (not your regular password).')
            except (OSError, smtplib.SMTPException) as e:
                last_err = e
            finally:
                if srv is not None:
                    try:
                        srv.quit()
                    except Exception:
                        pass
        raise Error(
            'Could not reach smtp.gmail.com (ports 465/587): %s. '
            'Your server may block outbound SMTP; try Gmail OAuth 2.0 '
            '(HTTPS) instead.' % last_err)

    # ---- token refresh & sending

    def _ensure_oauth_token(self, tok):
        provider = tok['provider']
        if tok.get('access_token') and self._now() < float(tok.get('expires_at', 0)) - 90:
            return tok
        refresh = tok.get('refresh_token')
        label = PROVIDER_LABELS.get(provider, provider)
        if not refresh:
            raise Error('%s session expired. Please sign in again.' % label)

        if provider == 'outlook':
            cid = self.outlook_client_id()
            if not cid:
                raise Error('Outlook Client ID is not configured.')
            form = urlencode({
                'client_id': cid,
                'grant_type': 'refresh_token',
                'refresh_token': refresh,
                'scope': OUTLOOK_SCOPES,
            }).encode('utf-8')
            _st, raw = self._http(
                OUTLOOK_TOKEN_URL, data=form,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                method='POST')
        elif provider == 'gmail_oauth':
            cid = self.gmail_client_id()
            sec = self.gmail_client_secret()
            if not cid or not sec:
                raise Error('Gmail OAuth Client ID and Client Secret are not configured.')
            form = urlencode({
                'client_id': cid,
                'client_secret': sec,
                'grant_type': 'refresh_token',
                'refresh_token': refresh,
            }).encode('utf-8')
            _st, raw = self._http(
                GMAIL_TOKEN_URL, data=form,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                method='POST')
        else:
            raise Error('unsupported OAuth provider: %r' % (provider,))

        new_tok = json.loads(raw.decode('utf-8'))
        access = new_tok.get('access_token')
        if not access:
            raise Error('Failed to refresh %s access token; please sign in again.' % label)
        tok['access_token'] = access
        if new_tok.get('refresh_token'):
            tok['refresh_token'] = new_tok['refresh_token']
        tok['expires_at'] = self._now() + int(new_tok.get('expires_in', 3600))
        if not tok.get('email'):
            if provider == 'outlook':
                em, nm = self._fetch_outlook_profile(access, new_tok.get('id_token'))
            else:
                em, nm = self._fetch_gmail_profile(access, new_tok.get('id_token'))
            if em:
                tok['email'] = em
            if nm:
                tok['name'] = nm
        self._save_token(tok)
        return tok

    def send_mail(self, to_addrs, cc_addrs, subject, body,
                  in_reply_to=None, references=None, from_name=None,
                  attachments=None):
        """Send a plain-text RFC 5322 email via the user's active mail provider."""
        with self._lock:
            tok = self._load_token()
            if not tok or not tok.get('provider'):
                raise Error('No sending email connected. Configure Gmail or Outlook from the top right first.')
            provider = tok['provider']
            if provider in ('outlook', 'gmail_oauth'):
                tok = self._ensure_oauth_token(tok)

        from_addr = (tok.get('email') or '').strip()
        if not from_addr:
            raise Error('Connected email address is unknown; please sign in again.')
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

        if provider == 'outlook':
            b64 = base64.b64encode(raw_mime)
            self._http(
                OUTLOOK_SEND_URL,
                data=b64,
                headers={
                    'Authorization': 'Bearer ' + tok['access_token'],
                    'Content-Type': 'text/plain',
                },
                method='POST',
            )
        elif provider == 'gmail_oauth':
            raw_b64url = base64.urlsafe_b64encode(raw_mime).decode('ascii')
            payload = json.dumps({'raw': raw_b64url}).encode('utf-8')
            self._http(
                GMAIL_SEND_URL,
                data=payload,
                headers={
                    'Authorization': 'Bearer ' + tok['access_token'],
                    'Content-Type': 'application/json; charset=utf-8',
                },
                method='POST',
            )
        elif provider == 'gmail_smtp':
            to_clean = _normalize_addrs(to_addrs)
            cc_clean = _normalize_addrs(cc_addrs)
            rcpts = [addr for _n, addr in getaddresses(to_clean + cc_clean) if addr]
            host = tok.get('smtp_host') or GMAIL_SMTP_HOST
            port = int(tok.get('smtp_port') or 465)
            use_ssl = (port == 465)
            srv = None
            try:
                srv = self._smtp(host, port, use_ssl)
                srv.login(from_addr, tok['app_password'])
                srv.sendmail(from_addr, rcpts, raw_mime)
            except smtplib.SMTPAuthenticationError:
                raise Error('Gmail SMTP authentication failed; please reconnect your App Password.')
            except (OSError, smtplib.SMTPException) as e:
                raise Error('Gmail SMTP send failed: %s' % e)
            finally:
                if srv is not None:
                    try:
                        srv.quit()
                    except Exception:
                        pass
        else:
            raise Error('unsupported mail provider: %r' % (provider,))

        return {
            'provider': provider,
            'provider_label': PROVIDER_LABELS.get(provider, provider),
            'message_id': msgid,
            'from': from_addr,
            'to': _normalize_addrs(to_addrs),
            'cc': _normalize_addrs(cc_addrs),
            'subject': ' '.join((subject or '').split()),
            'attachments': [a['filename'] for a in parsed_atts],
        }
