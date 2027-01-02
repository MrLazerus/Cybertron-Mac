"""Authenticated encryption for stored secrets: ChaCha20-Poly1305 as in RFC 8439, in plain Python.

Python's standard library has no cipher and Cybertron takes nothing from pip. Reaching into OpenSSL with
ctypes was tried and given up: with a Python that has OpenSSL built in, the process crashed. What is encrypted
here is short (a key, a token, at most 8000 characters), so a slow cipher is good enough, and what the tests run
is exactly what an installation runs. ``tests/test_secretbox.py`` has the vectors of the RFC; ``check`` runs one
of them before the first use, and nothing is encrypted or decrypted when it fails (``CryptoUnavailable``).

Python's integers do not take the same time for every value. That matters to somebody who can measure single
operations on chosen texts very often; here they happen when a setting is read, in a process that has the key
in its memory anyway.

    seal(key, text, purpose)    -> "cybsec1:<key id>:<base64url of nonce + ciphertext + tag>"
    unseal(key, token, purpose) -> text, or BadSecret

``purpose`` is authenticated with the text ("provider.api_key"), so that a value moved to another field does
not decrypt there. ``key_id`` names a key without telling anything about it: the keys are 32 random bytes.
The nonce is random; 96 bits are enough for the few thousand values that one key ever encrypts.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
import struct

PREFIX = "cybsec1:"
KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
MAX_BYTES = 256 * 1024
TOKEN_RE = re.compile(r"cybsec1:([0-9a-f]{16}):([A-Za-z0-9_-]{38,})")

_WORD = 0xFFFFFFFF
_CONSTANTS = struct.unpack("<4I", b"expand 32-byte k")
# Columns, then diagonals: the eight quarter rounds of a double round.
_QUARTERS = ((0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15),
             (0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14))
_PRIME = (1 << 130) - 5
_CLAMP = 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF


class CryptoUnavailable(RuntimeError):
    """The cipher does not give the right answer here, so it is not used."""


class BadSecret(ValueError):
    """Not one of our tokens, made with another key or for another purpose, or damaged."""


def _block(key: tuple[int, ...], counter: int, nonce: tuple[int, ...]) -> bytes:
    start = (*_CONSTANTS, *key, counter, *nonce)
    state = list(start)
    for _ in range(10):
        for a, b, c, d in _QUARTERS:
            va, vb, vc, vd = state[a], state[b], state[c], state[d]
            va = (va + vb) & _WORD
            vd ^= va
            vd = ((vd << 16) | (vd >> 16)) & _WORD
            vc = (vc + vd) & _WORD
            vb ^= vc
            vb = ((vb << 12) | (vb >> 20)) & _WORD
            va = (va + vb) & _WORD
            vd ^= va
            vd = ((vd << 8) | (vd >> 24)) & _WORD
            vc = (vc + vd) & _WORD
            vb ^= vc
            vb = ((vb << 7) | (vb >> 25)) & _WORD
            state[a], state[b], state[c], state[d] = va, vb, vc, vd
    return struct.pack("<16I", *((one + two) & _WORD for one, two in zip(state, start)))


def _chacha20(key: bytes, counter: int, nonce: bytes, data: bytes) -> bytes:
    """Encrypts and decrypts."""
    words, mark = struct.unpack("<8I", key), struct.unpack("<3I", nonce)
    stream = b"".join(_block(words, counter + n, mark) for n in range((len(data) + 63) // 64))[:len(data)]
    return (int.from_bytes(data, "little") ^ int.from_bytes(stream, "little")).to_bytes(len(data), "little")


def _poly1305(key: bytes, data: bytes) -> bytes:
    r, s = int.from_bytes(key[:16], "little") & _CLAMP, int.from_bytes(key[16:], "little")
    total = 0
    for at in range(0, len(data), 16):
        total = (total + int.from_bytes(data[at:at + 16] + b"\x01", "little")) * r % _PRIME
    return ((total + s) & ((1 << 128) - 1)).to_bytes(16, "little")


def _tag(key: bytes, nonce: bytes, sealed: bytes, extra: bytes) -> bytes:
    once = _block(struct.unpack("<8I", key), 0, struct.unpack("<3I", nonce))[:32]
    return _poly1305(once, b"".join((extra, bytes(-len(extra) % 16), sealed, bytes(-len(sealed) % 16),
                                     struct.pack("<QQ", len(extra), len(sealed)))))


def _sizes(key: bytes, nonce: bytes, data: bytes) -> None:
    if len(key) != KEY_BYTES or len(nonce) != NONCE_BYTES:
        raise ValueError("wrong length of key or nonce")
    if len(data) > MAX_BYTES:
        raise ValueError("too long to be a secret")


def encrypt(key: bytes, nonce: bytes, text: bytes, extra: bytes) -> bytes:
    """RFC 8439, 2.8: ciphertext and tag. Never twice with the same key and nonce."""
    _sizes(key, nonce, text)
    sealed = _chacha20(key, 1, nonce, text)
    return sealed + _tag(key, nonce, sealed, extra)


def decrypt(key: bytes, nonce: bytes, data: bytes, extra: bytes) -> bytes:
    """Nothing is decrypted before the tag has been found right."""
    _sizes(key, nonce, data)
    if len(data) < TAG_BYTES:
        raise BadSecret("damaged")
    sealed, tag = data[:-TAG_BYTES], data[-TAG_BYTES:]
    if not hmac.compare_digest(_tag(key, nonce, sealed, extra), tag):
        raise BadSecret("it does not belong to this key and place, or is damaged")
    return _chacha20(key, 1, nonce, sealed)


_checked = False


def check() -> None:
    """Raises CryptoUnavailable when the cipher does not work here (RFC 8439, 2.8.2)."""
    global _checked
    if _checked:
        return
    key, nonce = bytes(range(0x80, 0xa0)), bytes.fromhex("070000004041424344454647")
    extra = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
    text = (b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, "
            b"sunscreen would be it.")
    made = encrypt(key, nonce, text, extra)
    if made[-TAG_BYTES:].hex() != "1ae10b594f09e26a7e902ecbd0600691" or decrypt(key, nonce, made, extra) != text:
        raise CryptoUnavailable("the cipher gives wrong answers on this machine")
    _checked = True


def new_key() -> bytes:
    return os.urandom(KEY_BYTES)


def key_id(key: bytes) -> str:
    """The same in ``vm/gridctl`` and in the launchers on the host."""
    return hashlib.sha256(b"cybertron-key-id:" + key).hexdigest()[:16]


def is_token(value: object) -> bool:
    return isinstance(value, str) and TOKEN_RE.fullmatch(value) is not None


def token_key_id(token: str) -> str:
    found = TOKEN_RE.fullmatch(token)
    return found.group(1) if found else ""


def _extra(purpose: str, key_name: str) -> bytes:
    return ("cybertron-secret-1\0%s\0%s" % (key_name, purpose)).encode("utf-8", "surrogatepass")


def seal(key: bytes, text: str, purpose: str) -> str:
    check()
    name, nonce = key_id(key), os.urandom(NONCE_BYTES)
    made = encrypt(key, nonce, text.encode("utf-8", "surrogatepass"), _extra(purpose, name))
    return "%s%s:%s" % (PREFIX, name, base64.urlsafe_b64encode(nonce + made).decode("ascii").rstrip("="))


def unseal(key: bytes, token: str, purpose: str) -> str:
    check()
    found = TOKEN_RE.fullmatch(token) if isinstance(token, str) else None
    if found is None:
        raise BadSecret("not an encrypted value")
    name = key_id(key)
    if found.group(1) != name:
        raise BadSecret("encrypted with another key")
    try:
        raw = base64.urlsafe_b64decode(found.group(2) + "=" * (-len(found.group(2)) % 4))
        return decrypt(key, raw[:NONCE_BYTES], raw[NONCE_BYTES:], _extra(purpose, name)).decode("utf-8", "surrogatepass")
    except BadSecret:
        raise
    except (binascii.Error, ValueError):            # also UnicodeDecodeError, and a token that is too long
        raise BadSecret("damaged") from None
