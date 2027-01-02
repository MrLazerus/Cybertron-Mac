"""What is measured, what a clean-up takes away, and what it never touches (SPEC 4.6, "Storage")."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from cybertron import storage as storagemod
from cybertron import storage_data as data
from cybertron.runtime import Runtime
from storage_support import MB, StorageCase, ago, card

ALL = {"details": 90, "pictures": 90, "attached": 90}
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 5000


class CleanupCase(StorageCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ada = self.fill.program("Ada")
        self.ben = self.fill.program("Ben")

    async def preview(self, days=None, **more):
        return await self.call("POST", "/api/storage/preview", {"days": days or ALL, **more})

    async def cleanup(self, days=None, compact=False, **more):
        plan = await self.preview(days, **more)
        await self.call("POST", "/api/storage/cleanup", {"plan": plan["plan"], "compact": compact}, expect=202)
        await self.job_done()
        return plan, next(r for r in self.storage.results if r["kind"] == "cleanup")

    def images(self):
        return {row["id"] for row in self.db.q("SELECT id FROM messages WHERE image IS NOT NULL")}

    def attachments(self):
        return {row["id"] for row in self.db.q("SELECT id FROM message_images WHERE data IS NOT NULL")}

    def tool(self, mid):
        return json.loads(self.db.one("SELECT tool FROM messages WHERE id=?", (mid,))["tool"])

    def short(self, mid):
        return "trimmed" in self.tool(mid)


class MeasureTests(CleanupCase):
    async def test_the_numbers(self):
        self.fill.message(self.ada, 1, "héllo")                         # 6 bytes
        self.fill.card(self.ada, 1, 4000, image=b"i" * 700)
        self.fill.attached(self.ada, 1, 900)
        self.fill.history(self.ada, role="user", content="x" * 100)
        self.fill.message(self.ben, 1, "ben")
        self.db.x("INSERT INTO approvals(program_id, args) VALUES(?, '12345')", (self.ben,))
        (self.tmp / "data/programs/ada/brain").mkdir(parents=True)
        (self.tmp / "data/programs/ada/brain/NOTES.md").write_text("n" * 321)
        (self.tmp / "data/programs/ada/brain/link").symlink_to("/etc/hosts")
        (self.tmp / "data/update").mkdir()
        (self.tmp / "data/update/previous.db").write_bytes(b"o" * 1234)
        shown = await self.call("GET", "/api/storage")
        self.assertIsNone(shown["measured"])                            # nothing is counted by itself
        self.assertEqual(shown["copies"], {"previous_bytes": 1234, "replaced_bytes": 0})
        self.assertTrue((await self.call("POST", "/api/storage/measure", expect=202))["measuring"])
        await self.until(lambda: not self.storage.measuring, "it is measured")
        found = (await self.call("GET", "/api/storage"))["measured"]
        ada, ben = found["programs"]
        length = len(self.db.one("SELECT tool FROM messages WHERE tool IS NOT NULL")["tool"])
        self.assertEqual({k: ada[k] for k in ("name", "text", "details", "details_count", "pictures", "pictures_count", "attached",
                                              "attached_count", "brain", "imports", "approvals")},
                         {"name": "Ada", "text": 6 + len("look at this"), "details": length, "details_count": 1, "pictures": 700,
                          "pictures_count": 1, "attached": 900, "attached_count": 1, "brain": 321, "imports": 0, "approvals": 0})
        self.assertGreater(ada["mind"], 100)
        self.assertEqual((ben["text"], ben["details"], ben["approvals"]), (3, 0, 5))
        self.assertIsNone(ada["home"])                                  # not made with gridctl: not measured, and not 0
        self.assertEqual(found["homes_error"], "")

    async def test_the_home_folders_cannot_be_measured(self):
        async def broken(*args, **kwargs):
            raise storagemod.GridctlError("no such command")
        with mock.patch.object(self.ctx.gridctl, "run", broken):
            await self.call("POST", "/api/storage/measure", expect=202)
            await self.until(lambda: not self.storage.measuring, "it is measured")
        found = (await self.call("GET", "/api/storage"))["measured"]
        self.assertEqual((found["homes_error"], found["programs"][0]["home"]), ("The home folders could not be measured.", None))

    async def test_the_simulated_grid_has_numbers(self):
        await self.call("POST", "/api/programs", {"name": "Cleo"}, expect=201)
        await self.until(lambda: "cleo" in self.ctx.gridctl.backend.programs, "it is made")
        await self.call("POST", "/api/storage/measure", expect=202)
        await self.until(lambda: not self.storage.measuring, "it is measured")
        home = self.storage.measured["programs"][-1]["home"]
        self.assertEqual((home["browser"], home["more"]), (423_000_000, False))

    async def test_it_ends_for_an_upgrade(self):
        started = []

        def slow(reader, folder):
            started.append(1)
            while True:
                reader.q("SELECT 1")
        with mock.patch.object(storagemod.data, "measure", slow):
            await self.call("POST", "/api/storage/measure", expect=202)
            await self.until(lambda: started, "it reads")
            with mock.patch.object(self.ctx.updates, "hold", lambda: "waiting"):
                await self.until(lambda: not self.storage.measuring, "it ends")
        self.assertEqual((self.storage.measured, self.storage.measure_error), (None, ""))

    def test_the_same_words_for_sizes_as_on_the_page(self):
        for number, text in ((0, "0 B"), (999, "999 B"), (1500, "2 KB"), (999_499, "999 KB"), (999_500, "1 MB"), (1_250_000, "1.3 MB"),
                             (99_600_000, "100 MB"), (1_200_000_000, "1.2 GB"), (5 * 10**12, "5 TB")):
            self.assertEqual(storagemod.size_text(number), text)


class CardTests(unittest.TestCase):
    AT = "2027-01-05T10:00:00.000Z"

    def shorten(self, value):
        out = data.shorten_card(json.dumps(value), "cleanup", self.AT)
        return None if out is None else json.loads(out)

    def test_only_long_texts_get_short(self):
        full = {"call_id": "c", "name": "file_write", "status": "ok", "diff": "d" * 10, "duration": 3,
                "args": {"path": "a.txt", "content": "ä" * 5000, "deep": [{"x": "y" * 900}], "n": 4}, "result": "r" * 2000}
        out = self.shorten(full)
        for name in ("call_id", "name", "status", "diff", "duration"):
            self.assertEqual(out[name], full[name])
        self.assertEqual((out["args"]["path"], out["args"]["n"]), ("a.txt", 4))
        self.assertEqual(out["args"]["content"], "ä" * 200 + "\n[… 4,800 more characters removed to save space on 2027-01-05]")
        self.assertEqual(out["result"][:201], "r" * 200 + "\n")
        self.assertEqual(out["trimmed"], {"at": self.AT, "why": "cleanup", "args": {"content": 5000, "deep.0.x": 900}, "result": 2000})
        self.assertIsNone(self.shorten(out))                            # never twice

    def test_what_stays_as_it_is(self):
        for value in ({"status": "running", "result": "r" * 9000}, {"status": "awaiting_approval", "args": {"a": "x" * 9000}},
                      {"status": "ok", "result": "short"}, {"result": ["r" * 9000]}, {"args": "x" * 9000}, ["x" * 9000], "x" * 9000, None):
            self.assertIsNone(self.shorten(value), value)
        for text in (None, "", "{", "[" * 100_000, '{"result": "\\ud800%s"}' % ("x" * 4000)):
            self.assertIsNone(data.shorten_card(text, "cleanup"))       # and none of it raises
        self.assertIsNone(self.shorten({"a": "x" * 5000, "result": "", "args": {}}))


class RuleTests(CleanupCase):
    """Each rule on its own."""

    async def test_nothing_else_changes(self):
        """Every row stays, and every value apart from the three things."""
        await self.ctx.secrets.close()      # in the background it notes in settings how far it has looked through the texts
        for program in (self.ada, self.ben):
            for day in (400, 200, 100, 50, 1):
                self.fill.message(program, day, "words %d" % day)
                self.fill.card(program, day, image=PNG)
                self.fill.attached(program, day)
            self.fill.history(program, role="user", content="what it remembers")
        # The audit log and the flight recorder get an entry of the clean-up itself.
        rest = [row["name"] for row in self.db.q(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('audit','admin_events','sqlite_sequence')")]

        def everything():
            out = {name: self.db.q("SELECT * FROM %s ORDER BY 1" % name) for name in rest}
            for row in out["messages"]:
                row["image"], row["tool"] = None, row["tool"] and {k: v for k, v in json.loads(row["tool"]).items() if k not in ("result", "trimmed")}
            for row in out["message_images"]:
                row["data"] = None
            return out
        before = everything()
        plan, result = await self.cleanup()
        self.assertEqual(everything(), before)
        self.assertEqual(result["outcome"], "done")
        # Three of five are old enough. The newest three pictures stay, so two of the five can go.
        self.assertEqual(plan["totals"]["details"]["count"], 6)
        self.assertEqual(plan["totals"]["pictures"], {"count": 4, "bytes": 4 * len(PNG)})
        self.assertEqual(plan["totals"]["attached"], {"count": 6, "bytes": 30000})
        self.assertEqual(result["removed"], plan["totals"])
        self.assertEqual((result["freed"], result["programs"]), (plan["bytes"], [self.ada, self.ben]))
        entry = self.audit("storage.cleanup")[-1][1]
        self.assertEqual((entry["outcome"], entry["choice"], entry["programs"]), ("done", ALL, [self.ada, self.ben]))

    async def test_each_kind_and_its_age(self):
        cards, pictures = {}, []
        for day in (200, 91, 89):
            cards[day] = self.fill.card(self.ada, day)
            pictures.append(self.fill.attached(self.ada, day)[1])
        plan, _ = await self.cleanup({"details": 90})
        self.assertEqual([self.short(cards[day]) for day in (200, 91, 89)], [True, True, False])
        self.assertEqual(len(self.attachments()), 3)
        await self.cleanup({"attached": 180})
        self.assertEqual(self.attachments(), set(pictures[1:]))
        self.assertEqual((await self.preview({"details": 90}))["programs"], [])

    async def test_the_clock_was_set_back(self):
        """What is newer stays, also when something that looks older came after it."""
        old, new = self.fill.card(self.ada, 200), self.fill.card(self.ada, 2)
        wrong = self.fill.card(self.ada, 300)
        await self.cleanup()
        self.assertEqual([self.short(mid) for mid in (old, new, wrong)], [True, False, False])

    async def test_only_the_chosen_programs(self):
        ada, ben = self.fill.card(self.ada, 200), self.fill.card(self.ben, 200)
        plan, _ = await self.cleanup(programs=[self.ben])
        self.assertEqual([p["name"] for p in plan["programs"]], ["Ben"])
        self.assertEqual((self.short(ada), self.short(ben)), (False, True))

    async def test_the_newest_three_pictures_stay(self):
        ids = [self.fill.card(self.ada, 200, image=PNG) for _ in range(5)]
        self.fill.message(self.ada, 199)
        await self.cleanup({"pictures": 0})
        self.assertEqual(self.images(), set(ids[2:]))

    async def test_what_the_program_still_works_with_stays(self):
        pictures = [self.fill.card(self.ada, 200, image=PNG) for _ in range(5)]
        attached = [self.fill.attached(self.ada, 200) for _ in range(3)]
        self.fill.history(self.ada, role="tool", content="x", _image_msg=pictures[0], _image_mime="image/png")
        self.fill.history(self.ada, role="user", content="x", _images=[{"id": attached[0][1], "mime": "image/png", "tokens": 1}])
        self.db.x("INSERT INTO pending_inputs(message_id, program_id, source, text) VALUES(?,?,'user','x')", (attached[1][0], self.ada))
        await self.cleanup()
        self.assertEqual(self.images(), {pictures[0], *pictures[2:]})
        self.assertEqual(self.attachments(), {attached[0][1], attached[1][1]})

    async def test_what_the_preview_left_out_stays_although_it_is_free_by_now(self):
        """A program has worked between the preview and the answer, and needs its old pictures no longer."""
        old = [self.fill.card(self.ada, 200 - n, 300, image=PNG) for n in range(5)]
        mid, attached = self.fill.attached(self.ada, 190)
        used = self.fill.history(self.ada, role="user", content="x", _images=[{"id": attached}])
        waiting = self.fill.message(self.ada, 180, "", "tool_call", card(1, 9000, status="running"))
        self.fill.message(self.ada, 179)
        plan = await self.preview({"details": 90, "pictures": 90, "attached": 90})
        self.assertEqual({k: v["count"] for k, v in plan["totals"].items()}, {"details": 0, "pictures": 2, "attached": 0})
        newer = [self.fill.card(self.ada, 0, 300, image=PNG) for _ in range(3)]
        self.db.x("DELETE FROM history WHERE id=?", (used,))
        self.db.x("UPDATE messages SET tool=? WHERE id=?", (card(1, 9000), waiting))
        await self.call("POST", "/api/storage/cleanup", {"plan": plan["plan"]}, expect=202)
        await self.job_done()
        self.assertEqual(self.images(), set(old[2:]) | set(newer))
        self.assertEqual(self.attachments(), {attached})
        self.assertFalse(self.short(waiting))

    async def test_an_age_is_never_guessed(self):
        await self.call("POST", "/api/storage/preview", {"days": {"details": None}}, expect=400)

    async def test_a_card_that_waits_for_an_answer_stays(self):
        asked, other = self.fill.card(self.ada, 200), self.fill.card(self.ada, 200)
        self.db.x("INSERT INTO approvals(program_id, message_id, args, status) VALUES(?,?,'','pending')", (self.ada, asked))
        await self.cleanup()
        self.assertEqual((self.short(asked), self.short(other)), (False, True))

    async def test_a_program_that_works_is_left_out_and_named(self):
        ada, ben = self.fill.card(self.ada, 200), self.fill.card(self.ben, 200)
        self.ctx.runtime.busy = [{"id": self.ada, "name": "Ada", "status": "working", "queued": 0}]
        plan, result = await self.cleanup()
        self.assertEqual([(p["name"], p["busy"]) for p in plan["programs"]], [("Ada", True), ("Ben", False)])
        self.assertEqual((result["skipped"], self.short(ada), self.short(ben)), (["Ada"], False, True))

    async def test_it_can_be_repeated(self):
        mid = self.fill.card(self.ada, 200)
        await self.cleanup()
        before = self.tool(mid)
        _, result = await self.cleanup()
        self.assertEqual((result["freed"], self.tool(mid)), (0, before))

    async def test_more_than_one_step(self):
        for n in range(450):
            self.fill.message(self.ada, 200, card(n), "text") if n % 2 else self.fill.card(self.ada, 200, 1500)
        plan, result = await self.cleanup()
        self.assertEqual((plan["totals"]["details"]["count"], result["removed"]["details"]["count"]), (225, 225))

    async def test_many_pictures_on_one_message_and_small_steps(self):
        mid, _ = self.fill.attached(self.ada, 200)
        for n in range(1, 8):
            self.db.x("INSERT INTO message_images(message_id, program_id, position, size, data, created_at) VALUES(?,?,?,5,?,?)",
                      (mid, self.ada, n, b"x" * 5000, ago(200)))
        batches = []
        real = self.storage._batch
        with mock.patch.object(storagemod, "BATCH_BYTES", 6000), \
                mock.patch.object(self.storage, "_batch", lambda *a: (batches.append(1), real(*a))[1]):
            _, result = await self.cleanup()
        self.assertEqual((result["removed"]["attached"]["count"], self.attachments()), (8, set()))
        self.assertGreater(len(batches), 7)


class PlanTests(CleanupCase):
    async def test_a_plan_is_used_once_and_only_for_what_it_was_made_for(self):
        self.fill.card(self.ada, 200)
        plan = (await self.preview())["plan"]
        await self.call("POST", "/api/storage/limit", {"plan": plan}, expect=409)
        plan = (await self.preview())["plan"]
        await self.call("POST", "/api/storage/cleanup", {"plan": plan}, expect=202)
        await self.job_done()
        for gone in (plan, "made-up"):
            answer = await self.call("POST", "/api/storage/cleanup", {"plan": gone}, expect=409)
            self.assertEqual((answer["error"], answer["code"]), (storagemod.PLAN_GONE, "plan_gone"))

    async def test_an_old_plan(self):
        self.fill.card(self.ada, 200)
        plan = (await self.preview())["plan"]
        self.storage._plans[plan].made -= 601
        self.assertEqual((await self.call("POST", "/api/storage/cleanup", {"plan": plan}, expect=409))["code"], "plan_gone")

    async def test_numbers_that_were_given_out_again(self):
        """RESET deletes the messages, and SQLite gives their numbers to new ones. Those are never touched."""
        for _ in range(5):
            self.fill.card(self.ada, 200)
        plan = (await self.preview({"details": 90}))["plan"]
        self.db.x("DELETE FROM messages WHERE program_id=?", (self.ada,))
        fresh = [self.fill.card(self.ada, 0) for _ in range(6)]
        self.assertEqual((await self.call("POST", "/api/storage/cleanup", {"plan": plan}, expect=409))["code"], "plan_gone")
        self.assertFalse(any(self.short(mid) for mid in fresh))

    async def test_it_happens_between_two_steps(self):
        for _ in range(300):
            self.fill.card(self.ada, 200, 1500)
        plan = (await self.preview({"details": 90}))["plan"]
        fresh = []
        real = self.storage._batch

        def batch(*args):
            out = real(*args)
            if not fresh:
                self.db.x("DELETE FROM messages WHERE program_id=?", (self.ada,))
                fresh.extend(self.fill.card(self.ada, 0, 1500) for _ in range(400))
            return out
        with mock.patch.object(self.storage, "_batch", batch):
            await self.call("POST", "/api/storage/cleanup", {"plan": plan}, expect=202)
            await self.job_done()
        self.assertEqual(next(r for r in self.storage.results if r["kind"] == "cleanup")["outcome"], "changed")
        self.assertFalse(any(self.short(mid) for mid in fresh))

    async def test_arguments(self):
        for body in ({}, {"days": {}}, {"days": {"text": 1}}, {"days": {"details": -1}}, {"days": {"details": "x"}}, {"days": ALL, "programs": []},
                     {"days": ALL, "programs": ["1"]}, {"limit_mb": 1}, {"limit_mb": "x"}):
            await self.call("POST", "/api/storage/preview", body, expect=400)
        for path in ("cleanup", "limit"):
            await self.call("POST", "/api/storage/" + path, {}, expect=400)
        await self.call("POST", "/api/storage/stop", expect=409)
        self.assertEqual((await self.preview(programs=[12345]))["programs"], [])

    async def test_stopping_it(self):
        for _ in range(900):
            self.fill.card(self.ada, 200, 1500)
        plan = (await self.preview({"details": 90}))["plan"]
        answer = await self.call("POST", "/api/storage/cleanup", {"plan": plan}, expect=202)
        self.assertEqual((answer["job"]["kind"], answer["job"]["phase"], answer["job"]["total"]), ("cleanup", "removing", 900))
        self.assertTrue(answer["cannot"]["cleanup"])
        await self.call("POST", "/api/storage/preview", {"days": ALL}, expect=409)
        await self.until(lambda: self.storage.job.done, "something is removed")
        await self.call("POST", "/api/storage/stop")
        await self.job_done()
        result = self.storage.results[0]
        self.assertEqual(result["outcome"], "stopped")
        self.assertTrue(0 < result["removed"]["details"]["count"] < 900)
        self.assertEqual(sum(self.short(r["id"]) for r in self.db.q("SELECT id FROM messages")), result["removed"]["details"]["count"])

    async def test_during_an_upgrade(self):
        self.fill.card(self.ada, 200)
        plan = (await self.preview())["plan"]
        for state, active, words in (("waiting", False, "waiting to start"), ("active", True, "An upgrade is running")):
            with mock.patch.object(self.ctx.updates, "hold", lambda: state), mock.patch.object(self.ctx.updates, "active", lambda: active):
                self.assertIn(words, (await self.call("POST", "/api/storage/cleanup", {"plan": plan}, expect=409))["error"])
                self.assertIn(words, (await self.call("GET", "/api/storage"))["cannot"]["measure"])


class NextTests(CleanupCase):
    """What becomes of the space after a clean-up."""

    def heap(self):
        for _ in range(3):
            self.fill.attached(self.ada, 200, MB)

    async def next(self, **more):
        self.heap()
        _, result = await self.cleanup(**more)
        return result["next"], [r["mode"] for r in self.storage.results if r["kind"] == "compact"]

    async def test_it_is_given_back_by_itself(self):
        self.assertEqual(await self.next(), ("automatic", ["steps"]))
        self.assertEqual(self.db.space()["free_bytes"], 0)

    async def test_later_when_programs_work(self):
        self.ctx.runtime.busy = [{"id": self.ben, "name": "Ben", "status": "working", "queued": 0}]
        self.assertEqual(await self.next(), ("automatic", []))

    async def test_with_the_toggle_off(self):
        await self.call("PUT", "/api/storage/settings", {"auto": False})
        self.assertEqual(await self.next(), ("stays", []))
        self.assertEqual(await self.next(compact=True), ("steps", ["steps"]))
        self.ctx.runtime.busy = [{"id": self.ben, "name": "Ben", "status": "working", "queued": 0}]
        self.assertEqual((await self.next(compact=True))[0], "not_now")
        self.assertIn("Ben has unfinished work", self.storage.results[0]["reason"])

    async def test_a_little(self):
        self.storage.worth["steps"] = 100 * MB
        self.assertEqual(await self.next(compact=True), ("little", []))


class NextOlderTests(NextTests):
    """The same before the file was converted: nothing is given back without being asked."""
    converted = False

    async def test_it_is_given_back_by_itself(self):
        self.assertEqual(await self.next(), ("stays", []))

    async def test_later_when_programs_work(self):
        self.assertEqual(await self.next(compact=True), ("full", ["full"]))

    async def test_with_the_toggle_off(self):
        self.ctx.runtime.busy = [{"id": self.ben, "name": "Ben", "status": "working", "queued": 0}]
        self.assertEqual(await self.next(compact=True), ("not_now", []))

    async def test_a_little(self):
        self.storage.worth["full"] = 100 * MB
        self.assertEqual(await self.next(compact=True), ("little", []))


class ShownTests(CleanupCase):
    runtime = Runtime

    async def test_the_chat_says_what_was_removed(self):
        self.fill.card(self.ada, 200, image=PNG, name="screenshot")
        mid, image = self.fill.attached(self.ada, 200)
        for _ in range(3):
            self.fill.card(self.ada, 1, image=PNG)
        self.db.x("UPDATE message_images SET data=? WHERE id=?", (PNG, image))
        await self.cleanup()
        found = (await self.call("GET", "/api/programs/%d/messages" % self.ada))["messages"]
        self.assertEqual((found[0]["tool"]["has_image"], "trimmed" in found[0]["tool"]), (False, True))
        self.assertTrue(found[1]["images"][0]["removed"])
        self.assertNotIn("trimmed", found[2]["tool"])
        await self.call("GET", "/api/programs/%d/messages/%d/image" % (self.ada, found[0]["id"]), expect=404)
        await self.call("GET", "/api/programs/%d/messages/%d/images/%d" % (self.ada, mid, image), expect=404)

    async def test_the_model_is_told_when_an_attached_picture_is_gone(self):
        """It cannot come to this by the rules; an older version or a hand-made change could do it."""
        _, image = self.fill.attached(self.ada, 200)
        self.db.x("UPDATE message_images SET data=NULL")
        self.assertEqual(self.ctx.runtime._user_image({"id": image}, None), (None, "it is no longer stored"))

    async def test_what_the_server_had_counted_is_counted_again(self):
        state = self.ctx.runtime._state(self.ada)
        for _ in range(4):
            self.fill.card(self.ada, 200, image=PNG)
        self.fill.message(self.ada, 199)
        state.image_bytes = 4 * len(PNG)
        await self.cleanup()
        self.assertIsNone(state.image_bytes)

    async def test_one_event_names_the_programs(self):
        self.fill.card(self.ada, 200)
        seen = []
        with mock.patch.object(self.ctx.events, "publish", lambda kind, what=None: seen.append((kind, what))):
            await self.cleanup()
            await asyncio.sleep(0)
        self.assertEqual([what for kind, what in seen if kind == "storage.updated"], [{"programs": [self.ada]}])


class SecretTests(CleanupCase):
    """A card from before the upgrade, which the scrubber has not got to yet, with a secret where it is cut."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.ctx.secrets.close()
        self.secret = "".join("%02x" % (n * 37 % 256) for n in range(20))
        self.db.x("INSERT INTO resources(program_id, name, kind, env) VALUES(?, 'shop', 'api', ?)",
                  (self.ada, self.db.vault.seal_env({"SHOP_KEY": self.secret})))
        before = "x" * (data.KEEP_CHARS - 21) + " "
        self.card_id = self.fill.card(self.ada, 100, result=before + self.secret + "y" * 3000)
        self.fill.message(self.ada, 95)

    def assert_gone(self):
        text = self.db.one("SELECT tool FROM messages WHERE id=?", (self.card_id,))["tool"]
        self.assertTrue(self.short(self.card_id))
        self.assertNotIn(self.secret[:8], text)
        self.assertIn("[secret", text)

    async def test_a_secret_is_not_cut_in_two(self):
        self.assertIn(self.secret, self.tool(self.card_id)["result"])
        _, result = await self.cleanup({"details": 90})
        self.assertEqual((result["outcome"], result["removed"]["details"]["count"]), ("done", 1))
        self.assert_gone()

    async def test_nor_by_the_limit(self):
        for _ in range(60):
            self.fill.card(self.ada, 1, 3000)
        self.storage.limit.unit = 1000
        plan = await self.call("POST", "/api/storage/preview", {"limit_mb": 50})
        self.assertGreater(plan["totals"]["details"]["count"], 0)
        await self.call("POST", "/api/storage/limit", {"plan": plan["plan"]}, expect=202)
        await self.job_done()
        self.assert_gone()

    async def test_while_the_secrets_are_locked_only_pictures_go(self):
        plan = await self.preview({"details": 90})
        with mock.patch.object(self.db.vault, "state", "locked"):
            for days in ({"details": 90}, ALL):
                answer = await self.call("POST", "/api/storage/preview", {"days": days}, expect=409)
                self.assertEqual(answer["error"], storagemod.SECRETS_LOCKED)
            await self.call("POST", "/api/storage/cleanup", {"plan": plan["plan"], "compact": False}, expect=409)
            await self.call("POST", "/api/storage/preview", {"limit_mb": 50}, expect=409)
            await self.preview({"pictures": 90})
        self.assertFalse(self.short(self.card_id))


if __name__ == "__main__":
    unittest.main()
