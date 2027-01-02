"""The admin features as a whole (SPEC section 13): how they are wired into the server, and who may reach them."""

from __future__ import annotations

import base64
import re
import unittest

from test_foundation_support import H, Harness
from test_web_static import JS_FILES, api_paths, read, strip_js_comments

from cybertron.admin import ASK, BLOCK, CHECK_FAILED, GO, Verdict, strictest
from cybertron.admin.redact import HIDDEN, clip


def admin_routes(app) -> list[tuple[str, str]]:
    found = []
    for route in app.router.routes():
        path = route.resource.canonical if route.resource is not None else ""
        if path.startswith("/api/admin/") and route.method != "HEAD":
            found.append((route.method, path))
    return found


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()
        self.addAsyncCleanup(self.h.close)

    async def test_every_path_the_page_uses_is_a_route(self):
        known = {re.sub(r"\{[^}]*\}", "{}", path) for _, path in admin_routes(self.h.app)}
        for path in JS_FILES:
            for used in api_paths(strip_js_comments(read(path))):
                if used.startswith("/api/admin/"):
                    plain = used.split("?")[0]
                    shape = re.compile("^" + re.escape(plain).replace(r"\{\}", r"[^/]+") + "$")
                    self.assertTrue(plain in known or any(shape.match(one) for one in known), f"{path.name}: {used}")

    async def test_no_change_without_the_csrf_header(self):
        for method, path in admin_routes(self.h.app):
            if method == "GET":
                continue
            url = re.sub(r"\{[^}]*\}", "1", path)
            async with self.h.client.request(method, url, json={}) as answer:
                self.assertEqual(answer.status, 403, f"{method} {path}")

    async def test_no_change_from_another_site(self):
        for method, path in admin_routes(self.h.app):
            url = re.sub(r"\{[^}]*\}", "1", path)
            async with self.h.client.request(method, url, json={} if method != "GET" else None,
                                             headers={**H, "Origin": "http://evil.example"}) as answer:
                self.assertEqual(answer.status, 403, f"{method} {path}")


class PasswordModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_nothing_without_a_session(self):
        h = await Harness.start(auth_mode="password", login=False)
        self.addAsyncCleanup(h.close)
        for method, path in admin_routes(h.app):
            url = re.sub(r"\{[^}]*\}", "1", path)
            async with h.client.request(method, url, headers=H, json={} if method != "GET" else None) as answer:
                self.assertEqual(answer.status, 401, f"{method} {path}")


class VerdictTests(unittest.TestCase):
    def test_the_strictest_wins(self):
        ask, block = Verdict(ASK, "a"), Verdict(BLOCK, "b")
        self.assertEqual(strictest([GO, GO]), GO)
        self.assertEqual(strictest([GO, ask, block]), block)
        self.assertEqual(strictest([ask, Verdict(ASK, "c")]).text, "a\nc")


class FailClosedTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_check_that_breaks_refuses_the_call(self):
        h = await Harness.start()
        self.addAsyncCleanup(h.close)
        admin = h.app["ctx"].admin

        async def broken(*_):
            raise RuntimeError("broken")
        admin.rules.before_tool = admin.rules.before_model = broken
        with self.assertLogs("cybertron.admin", "ERROR"):
            self.assertEqual(await admin.before_tool({}, {}, "shell_exec", {}), Verdict(BLOCK, CHECK_FAILED))
            self.assertEqual(await admin.before_model({}, {}, None, "m", lambda: 1), Verdict(BLOCK, CHECK_FAILED))


class RedactTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()
        self.addAsyncCleanup(self.h.close)
        self.admin = self.h.app["ctx"].admin

    async def test_known_values(self):
        value = "plain" + "words" + "42"
        self.h.app["ctx"].db.x("INSERT INTO resources(program_id, name, kind, env) VALUES(0, 'r', 'note', ?)",
                               ('{"DB_LOGIN": "%s"}' % value,))
        self.assertNotIn(value, self.admin.redactor.text(f"x{value}y"))
        coded = base64.b64encode(value.encode()).decode()
        self.assertNotIn(coded, self.admin.redactor.text("echo " + coded))

    async def test_forms_of_keys(self):
        long = "a1B2" * 8
        for text in ("sk-" + long, "gh" + "p_" + long, "Authorization: Bearer " + long, "https://me:" + long + "@host/x",
                     "curl --token " + long, 'password = "' + long + '"', "MY_API_KEY=" + long):
            self.assertNotIn(long, self.admin.redactor.text(text), text)

    async def test_ordinary_text_stays(self):
        for text in ("max_tokens is 4096", "cd ~/Projects && ls -la", "The cat sat on the mat."):
            self.assertEqual(self.admin.redactor.text(text), text)

    async def test_values_below_a_telling_name(self):
        self.assertEqual(self.admin.redactor.value({"password": "abc", "n": 3, "list": ["x"]}), {"password": HIDDEN, "n": 3, "list": ["x"]})

    def test_clip_leaves_json(self):
        import json
        out = clip({"content": "x" * 100000, "path": "a"}, 4000)
        self.assertLessEqual(len(out), 4000)
        self.assertEqual(json.loads(out)["path"], "a")
