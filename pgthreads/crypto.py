"""Optional AES-256-GCM encryption for stored mail credentials and secrets.

Enabled automatically when PGTHREADS_SECRET_KEY is set in the environment.
Existing plaintext records remain readable for seamless migration, and if
PGTHREADS_SECRET_KEY is set while `cryptography` is missing, operations fail
closed instead of silently falling back to plaintext.
"""

import base64
import hashlib
import json
import os
import secrets
import threading

from .patch import Error

_PREFIX = 'enc:v1:'
_AAD = b'pgthreads-v1'
_SALT = b'pgthreads-secret-v1'
_KEY_CACHE = {}
_KEY_LOCK = threading.Lock()


def secret_key():
    return (os.environ.get('PGTHREADS_SECRET_KEY') or '').strip()


def _derive_key(raw_key):
    with _KEY_LOCK:
        dk = _KEY_CACHE.get(raw_key)
        if dk is not None:
            return dk
    dk = hashlib.scrypt(
        raw_key.encode('utf-8'), salt=_SALT, n=16384, r=8, p=1, dklen=32)
    with _KEY_LOCK:
        if len(_KEY_CACHE) > 32:
            _KEY_CACHE.clear()
        _KEY_CACHE[raw_key] = dk
    return dk


def _aesgcm(raw_key):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise Error(
            'PGTHREADS_SECRET_KEY is set, but the "cryptography" package is '
            'not installed. Install it with: pip install cryptography')
    return AESGCM(_derive_key(raw_key))


def encrypt_text(plaintext, key=None):
    """Encrypt plaintext with AES-256-GCM when a key is configured."""
    if not isinstance(plaintext, str) or not plaintext:
        return plaintext
    k = secret_key() if key is None else (key or '').strip()
    if not k:
        return plaintext
    if plaintext.startswith(_PREFIX):
        return plaintext
    nonce = secrets.token_bytes(12)
    ct = _aesgcm(k).encrypt(nonce, plaintext.encode('utf-8'), _AAD)
    return _PREFIX + base64.urlsafe_b64encode(nonce + ct).decode('ascii')


def decrypt_text(value, key=None):
    """Decrypt an enc:v1: string; pass through legacy plaintext values."""
    if not isinstance(value, str) or not value.startswith(_PREFIX):
        return value
    k = secret_key() if key is None else (key or '').strip()
    if not k:
        raise Error(
            'PGTHREADS_SECRET_KEY is required to decrypt stored credentials')
    b64 = value[len(_PREFIX):]
    try:
        raw = base64.urlsafe_b64decode(b64.encode('ascii'))
        if len(raw) < 28:
            raise ValueError('ciphertext too short')
        nonce, ct = raw[:12], raw[12:]
        pt = _aesgcm(k).decrypt(nonce, ct, _AAD)
        return pt.decode('utf-8')
    except Error:
        raise
    except Exception:
        raise Error(
            'Failed to decrypt stored credential; verify PGTHREADS_SECRET_KEY')


def encrypt_json(data, key=None):
    """Serialize a dict as JSON, encrypting the payload when a key is set."""
    k = secret_key() if key is None else (key or '').strip()
    if not k:
        return json.dumps(data, ensure_ascii=False, indent=2)
    raw = json.dumps(data, ensure_ascii=False)
    return json.dumps({'_enc': encrypt_text(raw, k)}, indent=2)


def decrypt_json(text, key=None):
    """Parse JSON from disk, transparently decrypting {'_enc': ...} envelopes."""
    data = json.loads(text)
    if isinstance(data, dict) and isinstance(data.get('_enc'), str):
        raw = decrypt_text(data['_enc'], key=key)
        inner = json.loads(raw)
        return inner if isinstance(inner, dict) else None
    return data if isinstance(data, dict) else None
