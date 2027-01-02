"""server/cybertron/secretbox.py: ChaCha20-Poly1305, against the published vectors of RFC 8439."""

from __future__ import annotations

import base64
import struct
import unittest
from unittest import mock

from cybertron import secretbox
from cybertron.secretbox import BadSecret, CryptoUnavailable, seal, unseal


def words(raw: bytes) -> tuple[int, ...]:
    return struct.unpack("<%dI" % (len(raw) // 4), raw)


class VectorTests(unittest.TestCase):
    """The examples in the RFC, so that the cipher is the real one and not one that only agrees with itself."""

    def test_block_function(self):                                      # 2.3.2
        made = secretbox._block(words(bytes(range(32))), 1, words(bytes.fromhex("000000090000004a00000000")))
        self.assertEqual(made.hex(), "10f1e7e4d13b5915500fdd1fa32071c4c7d1f4c733c068030422aa9ac3d46c4e"
                                     "d2826446079faa0914c2d705d98b02a2b5129cd1de164eb9cbd083e8a2503c4e")

    def test_keystream_of_zeros(self):                                  # A.1, 1 and 2
        made = secretbox._chacha20(bytes(32), 0, bytes(12), bytes(128))
        self.assertEqual(made.hex(), "76b8e0ada0f13d90405d6ae55386bd28bdd219b8a08ded1aa836efcc8b770dc7"
                                     "da41597c5157488d7724e03fb8d84a376a43b8f41518a11cc387b669b2ee6586"
                                     "9f07e7be5551387a98ba977c732d080dcb0f29a048e3656912c6533e32ee7aed"
                                     "29b721769ce64e43d57133b074d839d531ed1f28510afb45ace10a1f4b794d6f")

    def test_poly1305(self):                                            # 2.5.2
        key = bytes.fromhex("85d6be7857556d337f4452fe42d506a80103808afb0db2fd4abff6af4149f51b")
        self.assertEqual(secretbox._poly1305(key, b"Cryptographic Forum Research Group").hex(), "a8061dc1305136c6c22b8baf0c0127a9")

    def test_poly1305_at_the_edge_of_its_prime(self):                   # A.3, 7 to 9: wrong reductions show here
        two = bytes([2]) + bytes(31)
        ones = b"\xff" * 16
        self.assertEqual(secretbox._poly1305(two, ones).hex(), "03" + "00" * 15)
        one = bytes([1]) + bytes(31)
        self.assertEqual(secretbox._poly1305(one, ones + b"\xf0" + b"\xff" * 15 + b"\x11" + bytes(15)).hex(), "05" + "00" * 15)
        self.assertEqual(secretbox._poly1305(one, ones + b"\xfb" + b"\xfe" * 15 + b"\x01" * 16).hex(), "00" * 16)

    def test_aead(self):                                                # 2.8.2, the whole ciphertext
        key, nonce = bytes(range(0x80, 0xa0)), bytes.fromhex("070000004041424344454647")
        extra = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
        text = (b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, "
                b"sunscreen would be it.")
        made = secretbox.encrypt(key, nonce, text, extra)
        self.assertEqual(made.hex(), "d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d6"
                                     "3dbea45e8ca9671282fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b36"
                                     "92ddbd7f2d778b8c9803aee328091b58fab324e4fad675945585808b4831d7bc"
                                     "3ff4def08e4b7a9de576d26586cec64b61161ae10b594f09e26a7e902ecbd0600691")
        self.assertEqual(secretbox.decrypt(key, nonce, made, extra), text)


class SecretboxTests(unittest.TestCase):
    def setUp(self):
        self.key = secretbox.new_key()

    def test_round_trips(self):
        secretbox.check()
        for text in ("", "a", "x" * 15, "x" * 16, "x" * 17, "x" * 63, "x" * 64, "x" * 65, "with \" \\ and \u00e9\U0001f511", "line\nline",
                     "\udcff", "long " * 1600):
            token = seal(self.key, text, "resource.env:NAME")
            self.assertTrue(secretbox.is_token(token))
            self.assertEqual(unseal(self.key, token, "resource.env:NAME"), text)

    def test_nothing_of_the_text_or_the_key_is_in_the_token_and_no_two_are_equal(self):
        text = "plain-" + secretbox.new_key().hex()
        tokens = {seal(self.key, text, "p") for _ in range(20)}
        self.assertEqual(len(tokens), 20)
        for token in tokens:
            raw = base64.urlsafe_b64decode(token.split(":")[2] + "==")
            self.assertNotIn(text.encode(), raw)
            self.assertNotIn(self.key.hex(), token)

    def test_another_key_place_or_a_changed_byte_is_refused(self):
        token = seal(self.key, "the value", "provider.api_key")
        with self.assertRaises(BadSecret):
            unseal(secretbox.new_key(), token, "provider.api_key")
        with self.assertRaises(BadSecret):
            unseal(self.key, token, "provider.header:x-api-key")
        prefix, name, body = token.split(":")
        raw = bytearray(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))

        def refused(changed: bytes, what: object) -> None:
            with self.assertRaises(BadSecret, msg=what):
                unseal(self.key, "%s:%s:%s" % (prefix, name, base64.urlsafe_b64encode(changed).decode().rstrip("=")), "provider.api_key")
        for at in range(len(raw)):
            refused(bytes(raw[:at]) + bytes([raw[at] ^ 1]) + bytes(raw[at + 1:]), at)
        refused(bytes(raw[:-1]), "cut")
        refused(bytes(raw) + b"\0", "longer")

    def test_what_is_not_a_token(self):
        for value in ("", "plain", "cybsec1:", "cybsec1:0123456789abcdef:", "cybsec1:0123456789abcdef:short", None, 7,
                      seal(self.key, "x", "p") + "\n", " " + seal(self.key, "x", "p")):
            self.assertFalse(secretbox.is_token(value))
            with self.assertRaises(BadSecret):
                unseal(self.key, value, "p")

    def test_the_key_of_a_token_can_be_named_without_it(self):
        self.assertEqual(secretbox.token_key_id(seal(self.key, "x", "p")), secretbox.key_id(self.key))
        self.assertRegex(secretbox.key_id(self.key), r"\A[0-9a-f]{16}\Z")
        # gridctl and the launchers work it out on their own: this is the value all of them have to get.
        self.assertEqual(secretbox.key_id(bytes(range(32))), "d1528c4eb75913e8")

    def test_a_cipher_with_wrong_answers_is_not_used(self):
        token = seal(self.key, "x", "p")
        with mock.patch.object(secretbox, "_checked", False), mock.patch.object(secretbox, "_poly1305", lambda key, data: bytes(16)):
            for work in (secretbox.check, lambda: seal(self.key, "x", "p"), lambda: unseal(self.key, token, "p")):
                with self.assertRaises(CryptoUnavailable):
                    work()


if __name__ == "__main__":
    unittest.main()
