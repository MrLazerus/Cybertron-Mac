"""cybertron_common/redact.py: what is found, and what is left alone."""

from __future__ import annotations

import base64
import html
import json
import random
import secrets
import time
import unittest
from urllib.parse import quote, unquote

from cybertron_common.redact import Redactor, fill_in, header_values, label, secret_values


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
        for other in ("[secret OTHER hidden]", "[secret API_KEY part hidden]", "[secret API_KEY_part hidden]",
                      "[secret API_KEY hidden, encoded]", "[secret hidden]"):
            self.assertEqual(fill_in(other, {"API_KEY": self.key}), other)
        self.assertEqual(fill_in("a [secret API_KEY_part hidden]", {"API_KEY": "x", "API_KEY_part": self.key}), "a " + self.key)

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
                         {word: "DATABASE_URL password", word.replace("%40", "@"): "DATABASE_URL password decoded"})

    def test_a_token_as_the_user_name_of_a_url(self):
        token = fake_key()
        for rest in ("", ":", ":x-oauth-basic"):
            self.assertEqual(self.names(REPO_URL="https://%s%s@git.example.com/a/b.git" % (token, rest)), {token: "REPO_URL user"}, rest)
        raw = secrets.token_hex(8) + "%2F" + secrets.token_hex(4)
        self.assertEqual(set(self.names(REPO_URL="https://%s@git.example.com/a" % raw)), {raw, raw.replace("%2F", "/")})
        whole = "https://%s@errors.example.com/42" % secrets.token_hex(16)
        self.assertEqual(self.names(SENTRY_DSN=whole)[whole], "SENTRY_DSN")
        for user in ("somebody", "application-readonly-user", "ann.smith1985%40example.com", "backup-user-prod-01", "ApplicationReadonlyUser",
                     "ApplicationReadonlyUserAccount", "svc_reporting_2026", "SERVICE_ACCOUNT_01"):
            self.assertEqual(self.names(DATABASE_URL="postgres://%s@db.example.com/app" % user), {}, user)

    def test_secrets_in_the_query_of_a_url(self):
        word = "q/%s=" % secrets.token_hex(8)
        for name in ("api_key", "access%5Ftoken", "apiKey", "X-Amz-Signature", "sig", "password"):
            found = self.names(FEED_URL="https://api.example.com/v1?limit=10000000&%s=%s&format=something" % (name, quote(word, safe="")))
            part = "FEED_URL parameter " + unquote(name)
            self.assertEqual(found, {quote(word, safe=""): part, word: part + " decoded"}, name)
        plus = secrets.token_hex(6) + "+" + secrets.token_hex(6)
        self.assertEqual(set(self.names(FEED_URL="https://x.example.com/?token=" + plus)), {plus, plus.replace("+", " ")})
        both = secrets.token_hex(6) + "+%2F" + secrets.token_hex(6)
        self.assertEqual(self.names(DATABASE_URL="postgres://me:%s@db.example.com/app" % both), {
            both: "DATABASE_URL password", unquote(both): "DATABASE_URL password decoded",
            unquote(both).replace("+", " "): "DATABASE_URL password decoded as a form"})
        word = fake_key()
        for url in ("https://x.example.com/#access_token=" + word, "jdbc:postgresql://db.example.com/app?user=somebody&password=" + word,
                    "jdbc:sqlserver://db.example.com:1433;databaseName=application;password=" + word):
            self.assertEqual(list(self.names(FEED_URL=url)), [word], url[:30])
        self.assertEqual(self.names(
            FEED_URL="mongodb://db.example.com/app?authSource=administration&authMechanism=SCRAM-SHA-256&sslkey=/etc/ssl/private/app.pem"
                     "&token_uri=https://login.example.com/token&limit=10000000"), {})
        self.assertEqual(self.names(
            FEED_URL="https://x.example.com/items?sort_key=created_at&keywords=wireless-charger&author=somebody-else&page_token=abcdefgh12345678"
                     "&key=description&session=morning-group&auth=enabledness&certificate=standard-one"), {})
        self.assertEqual(list(self.names(MAPS_URL="https://x.example.com/?key=" + word)), [word])      # a weak name, but it looks like one

    def test_names_of_any_length(self):
        """Once this did not come to an end."""
        pem = "-----BEGIN SOMETHING-----\n" + "\n".join(secrets.token_hex(32) for _ in range(30)) + "\n-----END SOMETHING-----\n"
        for size in (1, 56, 57, 63, 64, 79, 80, 81, 200):
            name, word = "A" * size, "q%2F" + secrets.token_hex(8)
            for variables in ({name: "https://x.example.com/?access_token=%s&access_token=%s" % (word, fake_key())},
                              {name: json.dumps({"private_key": pem, name: "Bearer " + word})}, {"X_URL": "https://x.example.com/?%sapi_key=%s" % (name, word)}):
                found = secret_values(variables)
                self.assertGreaterEqual(len(found), 2)
                for one in found.values():
                    self.assertLessEqual(len(label(one)), 80)
            self.assertEqual(len(header_values({name: "Bearer " + word})), 2)
            labels = [label(one) for one in secret_values({name: json.dumps({"private_key": pem})}).values()]
            self.assertEqual(len(labels), len(set(labels)), size)       # every line can be put back

    def test_parameters_that_hold_no_value(self):
        for one in ("${SHOP_API_KEY}", "$SHOP_API_KEY", "{your_api_key}", "{{ shop_api_key }}", "<your-api-key>", "%SHOP_API_KEY%"):
            self.assertEqual(self.names(FEED_URL="https://x.example.com/?api_key=" + quote(one)), {}, one)
        self.assertEqual(self.names(FEED_URL="https://x.example.com/?compass=northwest&bypass=sometimes"), {})
        word = fake_key()
        for name in ("authorization", "authorizationToken", "auth_mode_key", "author_token"):
            self.assertEqual(list(self.names(FEED_URL="https://x.example.com/?%s=%s" % (name, word))), [word], name)
        word = "$uper" + secrets.token_hex(6)
        self.assertIn(word, self.names(FEED_URL="https://x.example.com/?password=" + quote(word)))
        for name in ("pass", "db_pass", "dbPass", "PASS"):
            self.assertEqual(len(self.names(FEED_URL="https://x.example.com/?%s=northwest" % name)), 1, name)

    def test_a_password_with_odd_characters_makes_no_parameter(self):
        made = "x" + base64.b64encode(secrets.token_bytes(10)).decode().replace("/", "x")
        for word in (made.replace("+", "x"), made, "+" + made, made[:5] + "+" + made[5:]):
            self.assertIn("==", word)
            form = {word.replace("+", " ").strip(): "DATABASE_URL password decoded as a form"} if "+" in word else {}
            self.assertEqual(self.names(DATABASE_URL="postgres://svc_auth:%s@db.example.com/app" % word), {word: "DATABASE_URL password", **form})

    def test_both_a_password_and_a_query(self):
        password, token = fake_key(), fake_key()
        self.assertEqual(self.names(FEED_URL="https://me:%s@x.example.com/?token=%s" % (password, token)),
                         {password: "FEED_URL password", token: "FEED_URL parameter token"})
        only = self.names(FEED_URL="https://x.example.com/?token=" + token)     # the name stays when the password comes later
        self.assertEqual(only, {token: "FEED_URL parameter token"})
        twice = self.names(FEED_URL="https://x.example.com/?token=%s&token=%s" % (password, token))
        self.assertEqual(twice, {password: "FEED_URL parameter token", token: "FEED_URL parameter token"})

    def test_the_names_of_parts_do_not_depend_on_other_variables(self):
        """programd and the server look at them in different company, and have to call them the same."""
        password, token = fake_key(), fake_key()
        url = "https://me:%s@x.example.com/?token=%s" % (password, token)
        self.assertEqual(self.names(A_PASSWORD=password, FEED_URL=url), {password: "A_PASSWORD", token: "FEED_URL parameter token"})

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
                         {"Bearer " + word: "Authorization", word: "Authorization value"})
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
