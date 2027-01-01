"""POST /api/programs/{id}/clipboard (SPEC Deviations "Desktop paste"), against the fake programd."""

from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import Harness  # noqa: E402
from test_pictures import GIF, JPEG, SVG, padded_png, webp  # noqa: E402

from cybertron.programd_client import make_png  # noqa: E402
from cybertron_common.clipboard import MAX_TEXT_BYTES  # noqa: E402

H = {"X-Cybertron": "1"}
PNG = make_png(64, 64)


class PasteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()
        self.program = await self.h.make_program("Alpha")
        self.path = f"/api/programs/{self.program['id']}/clipboard"
        self.fake = self.h.ctx.programd.backend
        await self.h.call("POST", f"/api/programs/{self.program['id']}/desktop", {"action": "start"})

    async def asyncTearDown(self):
        await self.h.close()

    async def control(self, holder="user"):
        await self.h.call("POST", f"/api/programs/{self.program['id']}/control", {"holder": holder})

    async def post(self, data, ctype, expect, headers=H, path=None):
        resp = await self.h.client.post(path or self.path, data=data, headers=dict(headers, **{"Content-Type": ctype}))
        body = await resp.text()
        self.assertEqual(resp.status, expect, body[:300])
        return json.loads(body)

    async def text(self, text, expect=200):
        return await self.post(json.dumps({"text": text}), "application/json", expect)

    async def pastes(self):
        entries = (await self.h.call("GET", "/api/audit"))["entries"]
        return [e for e in entries if e["action"] == "clipboard.paste"]

    def nothing_set(self):
        self.assertEqual(self.fake.clipboard, {})

    async def test_refused_without_user_control(self):
        await self.text("hello", 409)
        await self.post(PNG, "image/png", 409)
        await self.control()
        await self.control("program")
        out = await self.post(PNG, "image/png", 409)
        self.assertIn("Take control", out["error"])
        self.nothing_set()
        self.assertEqual(await self.pastes(), [])

    async def test_control_lost_during_the_upload(self):
        await self.control()

        async def body():
            yield PNG[:20]
            await self.control("program")
            yield PNG[20:]
        await self.post(body(), "image/png", 409)
        self.nothing_set()

    async def test_image_reaches_clipboard_and_inbox(self):
        await self.control()
        for data, mime, ext in ((PNG, "image/png", "png"), (JPEG, "image/jpeg", "jpg"), (GIF, "image/gif", "gif"),
                                (webp("VP8X", 64, 64), "image/webp", "webp")):
            out = await self.post(data, mime, 200)
            self.assertEqual((out["ok"], out["type"], out["size"]), (True, mime, len(data)))
            self.assertRegex(out["saved_path"], r"/\.cybertron/inbox/paste-\d{8}-\d{6}-[0-9a-f]{6}\." + ext + "$")
            self.assertEqual(self.fake.clipboard[self.program["slug"]], (mime, data))
            self.assertEqual(self.fake.files[self.program["slug"]][out["saved_path"]][0], data)

    async def test_type_comes_from_the_bytes(self):
        await self.control()
        out = await self.post(PNG, "image/gif", 200)
        self.assertEqual(out["type"], "image/png")

    async def test_image_larger_than_the_json_limit(self):
        await self.control()
        big = padded_png(6 * 1024 * 1024)
        self.assertGreater(len(big), 4 * 1024 * 1024)
        self.assertEqual((await self.post(big, "image/png", 200))["size"], len(big))

    async def test_bad_images(self):
        await self.control()
        for data in (SVG, b"", b"not an image", PNG[:50]):
            await self.post(data, "image/png", 400)
        for ctype in ("image/svg+xml", "image/bmp", "application/octet-stream", "text/plain", "multipart/form-data"):
            await self.post(PNG, ctype, 415)
        self.nothing_set()

    async def test_oversize_image_declared_or_chunked(self):
        await self.control()
        big = padded_png(10 * 1024 * 1024 + 1)
        await self.post(big, "image/png", 413)

        async def chunks():
            for i in range(0, len(big), 1 << 20):
                yield big[i:i + (1 << 20)]
        await self.post(chunks(), "image/png", 413)
        self.nothing_set()

    async def test_text(self):
        await self.control()
        for text in ("héllo ✓ \n  spaces kept  ", "x" * MAX_TEXT_BYTES, "é" * (MAX_TEXT_BYTES // 2)):
            out = await self.text(text)
            self.assertEqual((out["type"], out["size"], out["saved_path"]), ("text/plain", len(text.encode()), None))
            self.assertEqual(self.fake.clipboard[self.program["slug"]], ("text/plain", text.encode()))

    async def test_bad_text(self):
        await self.control()
        for text, status in (("", 400), (None, 400), (7, 400), ("a\x00b", 400), ("a\ud800b", 400),
                             ("x" * (MAX_TEXT_BYTES + 1), 413), ("é" * (MAX_TEXT_BYTES // 2 + 1), 413)):
            await self.text(text, status)
        await self.post(b'{"text":"\xff\xfe"}', "application/json", 400)
        self.nothing_set()

    async def test_audit_has_type_and_size_but_no_content(self):
        await self.control()
        await self.text("my-secret-words")
        await self.post(PNG, "image/png", 200)
        entries = await self.pastes()
        details = [e["detail"] if isinstance(e["detail"], dict) else json.loads(e["detail"]) for e in entries]
        slug = self.program["slug"]
        self.assertCountEqual(details, [{"slug": slug, "type": "text/plain", "size": 15},
                                        {"slug": slug, "type": "image/png", "size": len(PNG)}])
        self.assertNotIn("my-secret-words", json.dumps(await self.h.call("GET", "/api/audit")))

    async def test_route_guards(self):
        await self.control()
        await self.post(PNG, "image/png", 403, headers={})
        await self.post(PNG, "image/png", 403, headers=dict(H, Origin="http://evil.example"))
        await self.post(PNG, "image/png", 403, headers=dict(H, **{"Sec-Fetch-Site": "cross-site"}))
        await self.post(PNG, "image/png", 404, path="/api/programs/999/clipboard")
        self.nothing_set()

    async def test_desktop_down(self):
        await self.control()
        self.fake.down.add(self.program["slug"])
        await self.text("hello", 503)
        self.assertEqual(await self.pastes(), [])


if __name__ == "__main__":
    unittest.main()
