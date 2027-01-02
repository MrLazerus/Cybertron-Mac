"""Speech to text: the grid settings (GET/PUT /api/settings, /api/state) and POST /api/transcribe
forwarding a recording to a provider's /audio/transcriptions (a small aiohttp server here)."""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import H, Harness  # noqa: E402

from aiohttp import web  # noqa: E402

from cybertron import api_speech, llm  # noqa: E402

AUDIO = b"\x1aE\xdf\xa3" + b"fake webm audio" * 20


class TranscriptionServer:
    """Stands in for an OpenAI-compatible provider. ``mode`` picks the answer."""

    def __init__(self):
        self.mode = "ok"
        self.seen: list[dict] = []

    async def handle(self, request: web.Request) -> web.Response:
        form = await request.post()
        upload = form.get("file")
        self.seen.append({
            "authorization": request.headers.get("Authorization", ""),
            "x_org": request.headers.get("X-Org", ""),
            "content_type": request.headers.get("Content-Type", ""),
            "model": form.get("model"),
            "language": form.get("language"),
            "filename": getattr(upload, "filename", None),
            "file_type": getattr(upload, "content_type", None),
            "bytes": upload.file.read() if hasattr(upload, "file") else b"",
        })
        if self.mode == "401":
            return web.json_response({"error": {"message": "Incorrect API key provided"}}, status=401)
        if self.mode == "plain":
            return web.Response(text="  plain words \n", content_type="text/plain")
        return web.json_response({"text": " hello from the microphone "})

    def app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/v1/audio/transcriptions", self.handle)
        return app


async def serve(testcase, app) -> str:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    testcase.addAsyncCleanup(runner.cleanup)
    return "http://127.0.0.1:%d" % site._server.sockets[0].getsockname()[1]


class SpeechCase(unittest.IsolatedAsyncioTestCase):
    auth_mode = "none"

    async def asyncSetUp(self):
        self.h = await Harness.start(auth_mode=self.auth_mode)
        self.c = self.h.client
        self.call = self.h.call
        self.provider = TranscriptionServer()
        self.root = await serve(self, self.provider.app())

    async def asyncTearDown(self):
        await self.h.close()

    async def use_provider(self, **over) -> dict:
        body = {"name": "Speech", "base_url": self.root + "/v1", "model": "gpt-x", "api_key": "sk-speech-1",
                "headers": {"X-Org": "lab"}}
        body.update(over)
        provider = await self.h.make_provider(**body)
        await self.call("PUT", "/api/settings", {"speech": {"engine": "provider", "provider_id": provider["id"]}})
        return provider

    async def post_audio(self, data=AUDIO, content_type="audio/webm;codecs=opus", headers=None):
        hdrs = dict(H if headers is None else headers)
        hdrs["Content-Type"] = content_type
        resp = await self.c.post("/api/transcribe", data=data, headers=hdrs)
        return resp.status, await resp.json()


class SettingsTests(SpeechCase):
    async def test_defaults_and_round_trip(self):
        default = {"engine": "browser", "provider_id": None, "model": "whisper-1", "language": ""}
        self.assertEqual(await self.call("GET", "/api/settings"), {"speech": default})
        self.assertEqual((await self.call("GET", "/api/state"))["speech"], default)
        provider = await self.h.make_provider(base_url=self.root + "/v1")
        saved = await self.call("PUT", "/api/settings", {"speech": {
            "engine": "provider", "provider_id": provider["id"], "model": " whisper-large ", "language": "de-CH"}})
        want = {"engine": "provider", "provider_id": provider["id"], "model": "whisper-large", "language": "de-CH"}
        self.assertEqual(saved, {"speech": want})
        self.assertEqual(await self.call("GET", "/api/settings"), {"speech": want})
        self.assertEqual((await self.call("GET", "/api/state"))["speech"], want)
        db = self.h.ctx.db
        self.assertEqual(db.get_setting(api_speech.KEY_ENGINE), "provider")
        self.assertEqual(db.get_setting(api_speech.KEY_PROVIDER), str(provider["id"]))
        # partial update: the rest is kept; an empty model is the default again
        saved = await self.call("PUT", "/api/settings", {"speech": {"engine": "browser", "model": "", "language": ""}})
        self.assertEqual(saved["speech"], {"engine": "browser", "provider_id": provider["id"], "model": "whisper-1", "language": ""})
        actions = [e["action"] for e in self.h.ctx.audit.entries(20)]
        self.assertIn("settings.update", actions)

    async def test_validation(self):
        claude = await self.h.make_provider(name="Claude", protocol="anthropic", base_url="", model="claude-x")
        provider = await self.h.make_provider(name="Speech", base_url=self.root + "/v1")
        bad = [
            {"speech": {"engine": "cloud"}},
            {"speech": {"engine": "provider"}},                        # no provider chosen
            {"speech": {"engine": "provider", "provider_id": 999}},    # no such provider
            {"speech": {"engine": "provider", "provider_id": claude["id"]}},
            {"speech": {"provider_id": "1"}},
            {"speech": {"language": "english please"}},
            {"speech": {"engine": "provider", "provider_id": provider["id"], "language": "yue"}},
            {"speech": {"model": "x" * 201}},
            {"speech": "browser"},
            {"theme": "dark"},
        ]
        for body in bad:
            await self.call("PUT", "/api/settings", body, expect=400)
        answer = await self.call("PUT", "/api/settings", {"speech": {"engine": "provider", "provider_id": claude["id"]}}, expect=400)
        self.assertIn("Claude-protocol", answer["error"])
        self.assertEqual((await self.call("GET", "/api/settings"))["speech"]["engine"], "browser")
        # three-letter tags are fine for the browser engine only
        await self.call("PUT", "/api/settings", {"speech": {"language": "yue"}})
        await self.call("PUT", "/api/settings", {"speech": {"engine": "provider", "provider_id": provider["id"]}}, expect=400)
        await self.call("PUT", "/api/settings", {"speech": {"engine": "provider", "provider_id": provider["id"], "language": "en-US"}})
        # the stored provider is checked even when the body does not name it
        await self.call("PUT", "/api/settings", {"speech": {"engine": "browser"}})
        self.h.ctx.db.x("DELETE FROM providers WHERE id=?", (provider["id"],))
        await self.call("PUT", "/api/settings", {"speech": {"engine": "provider"}}, expect=400)

    async def test_change_is_announced(self):
        published = []
        original = self.h.ctx.events.publish
        self.h.ctx.events.publish = lambda kind, data: (published.append((kind, data)), original(kind, data))
        await self.call("PUT", "/api/settings", {"speech": {"language": "en-US"}})
        self.assertEqual(published[-1][0], "settings.updated")
        self.assertEqual(published[-1][1]["speech"]["language"], "en-US")


class TranscribeTests(SpeechCase):
    async def test_success_forwards_multipart_with_the_providers_key(self):
        await self.use_provider()
        await self.call("PUT", "/api/settings", {"speech": {"language": "en-US", "model": "whisper-9"}})
        status, body = await self.post_audio()
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"text": "hello from the microphone"})
        seen = self.provider.seen[-1]
        self.assertEqual(seen["authorization"], "Bearer sk-speech-1")
        self.assertEqual(seen["x_org"], "lab")
        self.assertTrue(seen["content_type"].startswith("multipart/form-data"))
        self.assertEqual(seen["model"], "whisper-9")
        self.assertEqual(seen["language"], "en")                 # ISO-639-1 part of the tag
        self.assertEqual(seen["filename"], "speech.webm")
        self.assertEqual(seen["file_type"], "audio/webm")
        self.assertEqual(seen["bytes"], AUDIO)
        # other recording types get the right extension; a plain-text answer is accepted too
        self.provider.mode = "plain"
        status, body = await self.post_audio(content_type="audio/mp4")
        self.assertEqual((status, body), (200, {"text": "plain words"}))
        self.assertEqual(self.provider.seen[-1]["filename"], "speech.mp4")
        # nothing of it ends up in the audit log
        self.assertNotIn("transcribe", " ".join(e["action"] for e in self.h.ctx.audit.entries(50)))

    async def test_no_language_is_left_out(self):
        await self.use_provider()
        status, _ = await self.post_audio(content_type="audio/ogg")
        self.assertEqual(status, 200)
        self.assertIsNone(self.provider.seen[-1]["language"])
        self.assertEqual(self.provider.seen[-1]["filename"], "speech.ogg")
        self.assertEqual(self.provider.seen[-1]["model"], "whisper-1")

    async def test_provider_without_transcription(self):
        await self.use_provider(base_url=self.root + "/other/v1")      # 404 there
        status, body = await self.post_audio()
        self.assertEqual(status, 502)
        self.assertIn(llm.NO_TRANSCRIPTION, body["error"])

    async def test_provider_refuses_the_key(self):
        await self.use_provider()
        self.provider.mode = "401"
        status, body = await self.post_audio()
        self.assertEqual(status, 502)          # never 401: that would mean "your session is gone"
        self.assertIn("API key", body["error"])

    async def test_a_locked_key(self):
        await self.use_provider()
        with mock.patch.object(llm, "transcribe", side_effect=llm.LLMError("The stored API keys are locked")):
            self.assertEqual(await self.post_audio(), (503, {"error": "The stored API keys are locked"}))

    async def test_unreachable_provider(self):
        await self.use_provider(base_url="http://127.0.0.1:9/v1")
        status, body = await self.post_audio()
        self.assertEqual(status, 502)
        self.assertIn("Cannot reach", body["error"])

    async def test_refusals(self):
        # browser engine (the default): the grid does not transcribe
        status, body = await self.post_audio()
        self.assertEqual(status, 409)
        provider = await self.use_provider()
        # empty, wrong type, too large
        self.assertEqual((await self.post_audio(data=b""))[0], 400)
        self.assertEqual((await self.post_audio(content_type="text/plain"))[0], 415)
        status, body = await self.post_audio(data=b"\0" * (api_speech.MAX_AUDIO_BYTES + 1))
        self.assertEqual(status, 413)

        async def chunks():                    # no Content-Length: the limit holds while reading
            for _ in range(26):
                yield b"\0" * (1024 * 1024)
        status, body = await self.post_audio(data=chunks())
        self.assertEqual(status, 413)
        self.assertEqual(len(self.provider.seen), 0)
        # CSRF header and Origin, as on every /api route
        self.assertEqual((await self.post_audio(headers={}))[0], 403)
        self.assertEqual((await self.post_audio(headers={**H, "Origin": "https://evil.example"}))[0], 403)
        # the provider turned into a Claude one after it was chosen
        self.h.ctx.db.x("UPDATE providers SET protocol='anthropic' WHERE id=?", (provider["id"],))
        status, body = await self.post_audio()
        self.assertEqual(status, 409)
        self.assertIn("Claude-protocol", body["error"])
        # the provider row vanished behind the API's back
        self.h.ctx.db.x("UPDATE providers SET protocol='openai' WHERE id=?", (provider["id"],))
        self.h.ctx.db.x("DELETE FROM providers WHERE id=?", (provider["id"],))
        status, body = await self.post_audio()
        self.assertEqual(status, 409)
        self.assertIn("no longer exists", body["error"])
        self.assertEqual(len(self.provider.seen), 0)

    async def test_deleting_the_provider_resets_speech_and_a_reused_id_is_not_used(self):
        await self.h.make_provider(name="First", base_url=self.root + "/v1")
        chosen = await self.use_provider(name="Chosen")
        published = []
        original = self.h.ctx.events.publish
        self.h.ctx.events.publish = lambda kind, data: (published.append((kind, data)), original(kind, data))
        await self.call("DELETE", f"/api/providers/{chosen['id']}")
        self.assertIn(("settings.updated", {"speech": {"engine": "browser", "provider_id": None,
                                                       "model": "whisper-1", "language": ""}}), published)
        newcomer = await self.h.make_provider(name="Newcomer", base_url=self.root + "/v1", api_key="sk-other")
        self.assertEqual(newcomer["id"], chosen["id"])          # SQLite hands the id out again
        status, body = await self.post_audio()
        self.assertEqual(status, 409)
        self.assertEqual(len(self.provider.seen), 0)
        self.assertEqual((await self.call("GET", "/api/settings"))["speech"]["engine"], "browser")
        # deleting another provider leaves the choice alone
        await self.call("PUT", "/api/settings", {"speech": {"engine": "provider", "provider_id": newcomer["id"]}})
        other = await self.h.make_provider(name="Other", base_url=self.root + "/v1")
        await self.call("DELETE", f"/api/providers/{other['id']}")
        self.assertEqual((await self.call("GET", "/api/settings"))["speech"]["provider_id"], newcomer["id"])

    async def test_answer_in_several_chunks(self):
        async def slow(request: web.Request) -> web.StreamResponse:
            await request.read()
            resp = web.StreamResponse(headers={"Content-Type": "application/json"})
            await resp.prepare(request)
            await resp.write(b'{"text": "hello ')
            await asyncio.sleep(0.2)
            await resp.write(b'world"}')
            await resp.write_eof()
            return resp
        app = web.Application()
        app.router.add_post("/v1/audio/transcriptions", slow)
        root = await serve(self, app)
        row = {"id": 1, "name": "s", "protocol": "openai", "base_url": root + "/v1", "api_key": "k", "model": "m"}
        self.assertEqual(await llm.transcribe(row, AUDIO, "audio/webm", "whisper-1"), "hello world")

    async def test_claude_provider_is_refused_by_the_client_too(self):
        row = {"id": 1, "name": "c", "protocol": "anthropic", "base_url": self.root, "api_key": "k", "model": "m"}
        with self.assertRaises(llm.TranscriptionError) as caught:
            await llm.transcribe(row, AUDIO, "audio/webm", "whisper-1")
        self.assertEqual(caught.exception.reply_status, 409)
        self.assertEqual(llm.audio_filename("audio/webm;codecs=opus"), "speech.webm")
        self.assertEqual(llm.audio_filename("audio/mpeg"), "speech.mp3")


class TranscribeLoginTests(SpeechCase):
    auth_mode = "password"

    async def asyncSetUp(self):
        self.h = await Harness.start(auth_mode="password", login=False)
        self.c = self.h.client
        self.call = self.h.call
        self.provider = TranscriptionServer()
        self.root = await serve(self, self.provider.app())

    async def test_session_required(self):
        status, _ = await self.post_audio()
        self.assertEqual(status, 401)
        await self.call("GET", "/api/settings", expect=401)
        await self.call("PUT", "/api/settings", {"speech": {"engine": "browser"}}, expect=401)
        await self.h.setup_and_login()
        await self.use_provider()
        status, body = await self.post_audio()
        self.assertEqual((status, body), (200, {"text": "hello from the microphone"}))


if __name__ == "__main__":
    unittest.main()
