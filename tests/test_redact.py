"""cybertron_common/redact.py: what is found, and what is left alone."""

from __future__ import annotations

import base64
import html
import json
import random
import secrets
import time
import unittest
from urllib.parse import quote

from cybertron_common.redact import Redactor, fill_in, header_values, secret_values


def fake_key(size: int = 32) -> str:
    """Looks like no provider's key, and is another one in each run."""
    return "zz" + secrets.token_urlsafe(size)


class FindTests(unittest.TestCase):
    def setUp(self):
        self.key = fake_key()
        self.red = Redactor({self.key: "API_KEY"}, cut=[self.key])

    def gone(self, text: str) -> str:
        out = self.red.text(text).replace("hidden, encoded]", "hidden]")
        self.assertIn("[secret API_KEY hidden]", out)
        self.assertEqual(self.red.text(out), out)
        return out

    def test_as_it_is(self):
        self.assertEqual(self.gone("a %s, b" % self.key), "a [secret API_KEY hidden], b")

    def test_encoded(self):
        raw = self.key.encode()
        for text in (raw.hex(), raw.hex().upper(), base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()):
            self.gone("x " + text + " y")
        for before in range(4):             # as a part of something that is encoded, as in "user:password"
            for after in range(4):
                text = base64.b64encode(b"u" * before + raw + b"w" * after).decode()
                self.assertLess(len(self.gone(text).replace("[secret API_KEY hidden]", "")), 16)

    def test_with_characters_that_get_escaped(self):
        value = "pä\"ss\\wo rd/%s+=&\n" % secrets.token_hex(4) + "x"
        red = Redactor({value: "PW"})
        for text in (value, json.dumps(value), json.dumps(value, ensure_ascii=False), quote(value), quote(value, safe=""),
                     json.dumps({"a": json.dumps({"b": value})})):
            self.assertRegex(red.text(text), r"\[secret PW hidden(, encoded)?\]")
        self.assertEqual(json.loads(red.text(json.dumps({"a": value}))), {"a": "[secret PW hidden, encoded]"})

    def test_how_other_languages_write_it(self):
        value = "aB3/%s/x&y<z>'\"q" % secrets.token_hex(4)
        red = Redactor({value: "PW"})
        go = json.dumps(value).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
        for text in (json.dumps(value).replace("/", "\\/"), go, html.escape(value), html.escape(value, quote=False),
                     html.escape(value).replace("&#x27;", "&#39;").replace("&quot;", "&#34;"), html.escape(value).replace("&#x27;", "&#039;"),
                     quote(value, safe="").replace("%2F", "%2f").replace("%3C", "%3c").replace("%3E", "%3e")):
            self.assertRegex(red.text(text), r"\[secret PW hidden, encoded\]")
            self.assertNotIn(value[4:12], red.text(text))

    def test_one_inside_another(self):
        red = Redactor({self.key: "SHORT", self.key + "tail-of-it": "LONG"})
        self.assertEqual(red.text(self.key + "tail-of-it " + self.key), "[secret LONG hidden] [secret SHORT hidden]")

    def test_next_to_a_cut(self):
        for text in ("abc %s\n[... 20 characters cut ...]\n%s def" % (self.key[:20], self.key[-15:]),
                     "abc %s\u2026 [file truncated]" % self.key[:9]):
            out = self.red.text(text)
            self.assertNotIn(self.key[:8], out)
            self.assertNotIn(self.key[-8:], out)
            # Not for somebody who could find it that way, letter by letter.
            self.assertEqual(Redactor({self.key: "API_KEY"}).text(text), text)
            self.assertEqual(self.red.whole.text(text), text)
        same = "nothing here\n[... 20 characters cut ...]\nor there"
        self.assertEqual(self.red.text(same), same)

    def test_cuts_that_somebody_else_wrote_cost_little(self):
        for key in (self.key, "zz" + secrets.token_hex(3999), "ab" * 20 + "c"):
            red = Redactor({key: "K"}, cut=[key])
            for text in ("[...]" * 400_000, "[... cut]" * 200_000, "[... cut] " * 200_000, "\u2026 [cut" * 200_000, "[... " * 400_000,
                         ("[... cut]" + key[:200]) * 2000, "[... cut]" + " " * 1_000_000 + "[... cut]", ("[... cut]" + key[:6] * 1500) * 60):
                start = time.perf_counter()
                red.text(text)
                self.assertLess(time.perf_counter() - start, 2, text[:20])
        noise = "[... cut] " * 1000                             # the real ones are at the beginning or at the end
        self.assertNotIn(self.key[:20], self.red.text(noise + self.key[:20] + "\n[... 20 characters cut ...]\n"))

    def test_structures(self):
        data = {self.key: [1, None, {"x": "a" + self.key}], "ok": "ok"}
        out = self.red.value(data)
        self.assertEqual(out, {self.key: [1, None, {"x": "a[secret API_KEY hidden]"}], "ok": "ok"})
        same = {"a": ["b", 1]}
        self.assertIs(self.red.value(same), same)

    def test_filled_in_again(self):
        text = self.red.text("password=%s;" % self.key)
        self.assertEqual(fill_in({"a": [text, 1]}, {"API_KEY": self.key}), {"a": ["password=%s;" % self.key, 1]})
        for other in ("[secret OTHER hidden]", "[secret API_KEY part hidden]", "[secret API_KEY hidden, encoded]", "[secret hidden]"):
            self.assertEqual(fill_in(other, {"API_KEY": self.key}), other)

    def test_nothing_to_hide(self):
        red = Redactor({})
        self.assertFalse(red)
        self.assertEqual((red.text("abcdefghij"), red.stream().feed("x"), red.byte_stream().feed(b"x")), ("abcdefghij", "x", b"x"))

    def test_the_name_cannot_break_anything(self):
        self.assertEqual(Redactor({self.key: 'A" ]\n<b>'}).text(self.key), "[secret A_b hidden]")
        self.assertEqual(Redactor({self.key: ""}).text(self.key), "[secret hidden]")


class StreamTests(unittest.TestCase):
    def test_every_way_to_split(self):
        key = fake_key(12)
        red = Redactor({key: "K", "other-" + key: "O"})
        text = "ä %s, %s; other-%s %s" % (key, key[:7], key, key[:5])
        for size in range(1, 30):
            stream = red.stream()
            out = "".join(stream.feed(text[i:i + size]) for i in range(0, len(text), size)) + stream.flush()
            self.assertEqual(out, red.text(text))
            data, stream = text.encode(), red.byte_stream()
            out = b"".join(stream.feed(data[i:i + size]) for i in range(0, len(data), size)) + stream.flush()
            self.assertEqual(out.decode(), red.text(text))

    def test_ordinary_text_is_not_held_back(self):
        stream = Redactor({fake_key(): "K"}).stream()
        self.assertEqual(stream.feed("Hello there. "), "Hello there. ")

    def test_random(self):
        rng = random.Random(7)
        for _ in range(300):
            values = {"".join(rng.choice("ab") for _ in range(rng.randint(8, 12))): "N%d" % n for n in range(3)}
            red, text = Redactor(values), "".join(rng.choice("abc") for _ in range(200))
            stream, out, at = red.stream(), "", 0
            while at < len(text):
                step = rng.randint(1, 9)
                out += stream.feed(text[at:at + step])
                at += step
            out += stream.flush()
            for value in values:
                self.assertNotIn(value, out)
                self.assertNotIn(value, red.text(text))


class WhichTests(unittest.TestCase):
    def names(self, **variables: str) -> dict[str, str]:
        return secret_values(variables)

    def test_secrets(self):
        word = fake_key()
        for name in ("API_KEY", "DB_PASSWORD", "GH_TOKEN", "SOMETHING", "WEBHOOK_URL"):
            self.assertEqual(self.names(**{name: word}), {word: name})
        hook = "https://hooks.example.com/" + word
        self.assertEqual(self.names(WEBHOOK_URL=hook), {hook: "WEBHOOK_URL"})

    def test_what_is_left_alone(self):
        self.assertEqual(self.names(
            DB_HOST="db.internal.example", PORT="54321123", AWS_REGION="eu-central-1", USERNAME="somebody-long", API_URL="https://api.example.com/v1",
            PASSWORD="short", DB_PASS="password", FLAG="enabledness", KEY_FILE="/home/me/.ssh/id_file", SECRET="aaaaaaaaaaaa", EMPTY=""), {})

    def test_in_a_url(self):
        word = "p%40" + secrets.token_hex(8)
        self.assertEqual(self.names(DATABASE_URL="postgres://me:%s@db.example.com/app" % word),
                         {word: "DATABASE_URL part", word.replace("%40", "@"): "DATABASE_URL part"})

    def test_a_key_file(self):
        lines = [secrets.token_hex(32) for _ in range(3)]
        pem = "-----BEGIN SOMETHING-----\n" + "\n".join(lines) + "\n-----END SOMETHING-----\n"
        found = self.names(PEM_KEY=pem)
        self.assertEqual(set(found), {pem.strip(), *lines})
        account = json.dumps({"type": "service_account", "project_id": "my-long-project", "private_key": pem})
        found = self.names(ACCOUNT=account)
        self.assertTrue({account, pem.strip(), *lines} == set(found), sorted(map(len, found)))

    def test_headers(self):
        word = fake_key()
        self.assertEqual(header_values({"Authorization": "Bearer " + word, "User-Agent": "something/1.0", "Accept": "application/json"}),
                         {"Bearer " + word: "Authorization", word: "Authorization part"})
        basic = base64.b64encode(("me:" + word).encode()).decode()
        self.assertIn(word, header_values({"Authorization": "Basic " + basic}))

    def test_fast_enough(self):
        red = Redactor({fake_key(): "K%d" % n for n in range(50)})
        text = "An ordinary line of some output.\n" * 2000
        start = time.perf_counter()
        for _ in range(5):
            red.text(text)
        stream = red.stream()
        for at in range(0, 20000, 4):
            stream.feed(text[at:at + 4])
        self.assertLess(time.perf_counter() - start, 3)


if __name__ == "__main__":
    unittest.main()
