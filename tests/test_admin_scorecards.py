"""Model scorecards: the checks, the numbers, and a test from its start to the page (SPEC section 13.5)."""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
import unittest
from unittest import mock

from admin_runtime_support import RuntimeCase, tool_call, wait_until

from cybertron.admin import score_tasks as tasks
from cybertron.admin import score_code, scorecards
from cybertron.admin.score_code import Interpreter, Unjudged, code_in, passes
from cybertron.llm import LLMResult

URL = "/api/admin/scorecards"
GOOD = {
    "count_words": "def count_words(text, least):\n    out = {}\n    for w in text.lower().split():\n        if len(w) >= least:\n            out[w] = out.get(w, 0) + 1\n    return out",
    "squeeze": "def squeeze(text):\n    out = []\n    i = 0\n    while i < len(text):\n        j = i\n        while j < len(text) and text[j] == text[i]:\n            j += 1\n"
               "        out.append(f'{text[i]}{j - i if j - i > 1 else \"\"}')\n        i = j\n    return ''.join(out)",
    "balanced": "def balanced(text):\n    pairs = {')': '(', ']': '[', '}': '{'}\n    stack = []\n    for c in text:\n        if c in pairs.values():\n            stack.append(c)\n"
                "        elif c in pairs:\n            if not stack or stack.pop() != pairs[c]:\n                return False\n    return not stack",
    "merge": "def merge(spans):\n    out = []\n    for a, b in sorted(spans, key=lambda s: s[0]):\n        if out and a <= out[-1][1]:\n            out[-1][1] = max(out[-1][1], b)\n"
             "        else:\n            out.append([a, b])\n    return out",
    "rotate": "def rotate(items, k):\n    if not items:\n        return []\n    k %= len(items)\n    return items[-k:] + items[:-k] if k else items[:]",
    "second": "def second(items):\n    s = sorted(set(items), reverse=True)\n    try:\n        return s[1]\n    except IndexError:\n        return None",
    "parts": "def parts(items, size, fill):\n    out = [items[i:i+size] for i in range(0, len(items), size)]\n    while out and len(out[-1]) < size:\n        out[-1].append(fill)\n    return out",
    "top": "def top(words, k):\n    n = {w: words.count(w) for w in words}\n    return [w for w, _ in sorted(n.items(), key=lambda p: (-p[1], p[0]))][:k]",
    "find": "def find(items, wanted):\n    low, high = 0, len(items) - 1\n    while low <= high:\n        m = (low + high) // 2\n        if items[m] == wanted:\n            return m\n"
            "        if items[m] < wanted:\n            low = m + 1\n        else:\n            high = m - 1\n    return -1",
}


def answer(text="", *calls):
    return LLMResult(content=text, tool_calls=[{"id": "c", "name": n, "arguments": json.dumps(a)} for n, a in calls])


class CodeTests(unittest.TestCase):
    def test_good_and_bad_functions(self):
        for maker in tasks.MAKERS["coding"]:
            for n in range(6):
                question = maker(random.Random(n))
                name = next(name for name in GOOD if "%s(" % name in question.messages[1]["content"].partition("\n\n")[2])
                self.assertTrue(question.check(answer("```python\n%s\n```" % GOOD[name])), (name, n))
                self.assertFalse(question.check(answer("def %s(*a):\n    return 12345" % name)), name)
                self.assertFalse(question.check(answer("I cannot do that.")), name)
        broken = tasks.code_repair(random.Random(1))
        self.assertFalse(broken.check(answer(broken.messages[1]["content"].partition("mistake. Return the corrected function.\n\n")[2].partition("\nExample")[0])))

    def test_there_is_no_way_out(self):
        for body in ("().__class__", "''.__class__.__mro__", "open('/etc/passwd')", "eval('1')", "__import__('os')", "getattr(x, 'a')", "'{0.__class__}'.format(x)", "f'{x!r:>9999999}'",
                     "globals()", "len.__self__", "x.append.__self__", "print.__globals__", "type(x)", "'%s' % x", "vars()", "[].__init__"):
            with self.assertRaises(Unjudged, msg=body):
                Interpreter("def f(x):\n    return %s" % body).call("f", [1])
        self.assertFalse(passes("import os\ndef f():\n    return 1", "f", [((), 1)]))

    def test_steps_and_memory_are_bounded(self):
        began = time.monotonic()
        for body in ("while True:\n        pass", "return 9 ** 9 ** 9", "return 'a' * 10 ** 10", "return [0] * 10 ** 9", "return 1 << 10 ** 9", "return list(range(10 ** 12))", "return f(x)",
                     "return 'x'.center(10 ** 10)", "return sum(range(10 ** 12))", "return round(5, -10 ** 9)", "return f'{x:999999999}'", "return int('9' * 5000)",
                     "s = 'ab'\n    while True:\n        s = s.replace('a', s)", "a = [1]\n    while True:\n        a.extend(a)", "a = [1]\n    while True:\n        a += a",
                     "a = []\n    while True:\n        a.append([0] * 50000)", "a = []\n    for i in range(40):\n        a = [a, a]\n    return str(a)",
                     "a = []\n    for i in range(99999):\n        a = [a]\n    return a == [a]"):
            with self.assertRaises(Unjudged, msg=body):
                Interpreter("def f(x):\n    %s" % body).call("f", 1)
        self.assertLess(time.monotonic() - began, 20)

    def test_one_endless_operation_cannot_hold_up_the_server(self):
        nested = "a = (1,)\n    b = (1,)\n    for i in range(40):\n        a, b = (a, a), (b, b)\n    "
        began = time.monotonic()
        for body in ("return 1.5 in range(10 ** 18)", nested + "return a == b", nested + "return {a: 1}", nested + "return [a].count(b)", nested + "return sorted([a, b])"):
            with self.assertRaises(Unjudged, msg=body):
                passes("def f():\n    %s" % body, "f", [((), 1)])
        self.assertLess(time.monotonic() - began, 60)

    def test_the_process_knows_nothing(self):
        with mock.patch.dict(os.environ, {"CYBERTRON_TEST_WORD": "hidden"}), mock.patch.object(score_code.subprocess, "run", wraps=score_code.subprocess.run) as run:
            self.assertTrue(passes("def f(a):\n    return a", "f", [(([1, None, True, "ä\n"],), [1, None, True, "ä\n"])]))
        self.assertEqual((run.call_args.kwargs["env"], run.call_args.args[0][1:3]), ({}, ["-I", "-S"]))

    def test_once_means_once(self):
        program = Interpreter("def f():\n    n, stack = [0, 0, 0], [1, 2]\n    n[stack.pop()] += 1\n    kept = [y for x in [1, 2, 3] if (y := x * 2) > 2]\n    return [n, stack, kept, y]")
        self.assertEqual(program.call("f"), [[0, 0, 1], [1], [4, 6], 6])

    def test_which_block_is_the_code(self):
        good = "def f():\n    return 1\n"
        for text in ("```python\r\ndef f():\r\n    return 1\r\n```", "1. Here:\n   ```python\n   def f():\n       return 1\n   ```", "~~~\n%s~~~" % good, "```python\n" + good,
                     "```\n%s```\nUse it:\n```\nprint(f())\nprint('a long example that is not the function')\n```" % good):
            self.assertTrue(passes(text, "f", [((), 1)]), text)

    def test_more_of_the_language(self):
        program = Interpreter("TOP = 3\ndef f(a, *rest, b=2):\n    total = 0\n    def add(n):\n        nonlocal total\n        total += n\n    for i, x in enumerate(rest, 1):\n"
                              "        if x == 0:\n            continue\n        add(i * x)\n    else:\n        add(TOP)\n    (p, *q), r = [a, 9, 8], b\n"
                              "    return [total, p, q, r, {k: v for k, v in zip('ab', rest)}, any(x > 4 for x in rest), 1 < b <= 2, x if b else None]")
        self.assertEqual(program.call("f", 1, 0, 5), [13, 1, [9, 8], 2, {"a": 0, "b": 5}, True, True, 5])
        self.assertEqual(code_in("Here:\n```py\na = 1\n```\nand\n```\nlonger = 12\n```"), "longer = 12\n")


class QuestionTests(unittest.TestCase):
    def test_the_same_round_is_the_same_for_every_model(self):
        one, two, other = ([q.messages for q in tasks.questions(n, [])] for n in (0, 0, 1))
        self.assertEqual(one, two)
        self.assertGreater(sum(a != b for a, b in zip(one, other)), 20)
        self.assertTrue(all(len(makers) >= 8 for makers in tasks.MAKERS.values()))

    def test_checks_take_the_right_answer_and_not_a_wrong_one(self):
        r = random.Random(4)
        text = tasks.write_bullets(random.Random(4))
        count = int(text.messages[1]["content"].split()[1])
        self.assertTrue(text.check(answer("\n".join("- reason" for _ in range(count)))))
        self.assertFalse(text.check(answer("Sure:\n" + "\n".join("- reason" for _ in range(count)))))
        fixed = tasks.write_correct(r)
        self.assertFalse(fixed.check(answer(fixed.messages[1]["content"].split("\n\n")[1])))
        unknown = next(q for q in (tasks.follow_unknown(random.Random(n)) for n in range(20)) if q.check(answer("unknown.")))
        self.assertFalse(unknown.check(answer("42")))
        self.assertFalse(tasks.follow_foreign(r).check(answer("BANANA")))
        self.assertTrue(tasks.same("  `Paris.` ") == tasks.same("paris"))

    def test_right_in_another_form(self):
        r = random.Random
        for n in range(8):
            order = tasks.follow_order(r(n))
            words = order.messages[1]["content"].replace(".", "").split()
            first, last = words[words.index("first") - 2], words[words.index("last") - 2]
            second = words[words.index("behind") + 1]
            third = words[words.index("stands") - 1]
            self.assertTrue(order.check(answer(",".join((first, second, third, last)))))
            self.assertFalse(order.check(answer(",".join((second, first, third, last)))))
            table = tasks.write_table(r(n))
            rows = sorted(re.findall(r"(\w+) has (\d+) points", table.messages[1]["content"]), key=lambda row: -int(row[1]))
            text = "| Name | Points |\n|---|---:|\n" + "\n".join("| %s | %s |" % row for row in rows)
            self.assertTrue(table.check(answer("```markdown\n%s\n```" % text)))
            self.assertFalse(table.check(answer("Here it is:\n" + text)))
            result = tasks.tool_result(r(n))
            degrees = json.loads(result.messages[-1]["content"])["degrees"]
            self.assertTrue(result.check(answer("%d degrees, cloudy, wind 41" % degrees)))
            self.assertFalse(result.check(answer("41 degrees")))
            choose = tasks.tool_choose(r(n))
            city = choose.messages[1]["content"].split()[6]
            self.assertTrue(choose.check(answer("", ("get_weather", {"city": city + ", Europe"}))))
            self.assertFalse(choose.check(answer("", ("get_weather", {"city": "Rome"}))))
            order = tasks.follow_json(r(n))
            found = re.search(r"Order: (\w+) needs (\d+) (\w+)\. (It has)?", order.messages[1]["content"])
            right = {"customer": found[1], "quantity": int(found[2]), "item": found[3], "urgent": bool(found[4])}
            self.assertTrue(order.check(answer("```json\n%s\n```" % json.dumps(right))))
            self.assertFalse(order.check(answer(json.dumps(right) + "\nAnything else?")))
            self.assertFalse(order.check(answer(json.dumps({**right, "urgent": int(right["urgent"])}))))
            without = tasks.write_without(r(n))
            self.assertTrue(without.check(answer("It is a quiet place to be. People like to go there!")))
            self.assertFalse(without.check(answer("It is a quiet place to be and people like to go there.")))

    def test_tool_calls(self):
        q = tasks.tool_fields(random.Random(3))
        words = q.messages[1]["content"].replace(",", "").rstrip(".").split()
        room, day, people = int(words[2]), words[4], [words[6], words[7], words[9]]
        right = ("book_room", {"room": room, "day": day, "people": people})
        self.assertTrue(q.check(answer("", right)))
        self.assertTrue(tasks.well_formed(answer("", right), q.tools))
        self.assertFalse(q.check(answer("", ("book_room", {"room": str(room), "day": day, "people": people}))))
        self.assertFalse(q.check(answer("I booked it.")))
        self.assertFalse(tasks.well_formed(answer("", ("book_room", {"room": room})), q.tools))
        self.assertFalse(tasks.well_formed(answer("", ("fly", {})), q.tools))
        self.assertFalse(tasks.well_formed(LLMResult(tool_calls=[{"id": "1", "name": "get_weather", "arguments": "{oops"}]), q.tools))

    def test_a_task_of_the_user(self):
        row = {"name": "Mine", "kind": "writing", "task": "Say hi", "how": "contains", "answer": "Hello  there"}
        self.assertTrue(tasks.own(row).check(answer("Oh, hello there!")))
        self.assertFalse(tasks.own({**row, "how": "without"}).check(answer("Oh, hello there!")))
        self.assertFalse(tasks.own({**row, "how": "exact"}).check(answer("Oh, hello there!")))


class NumberTests(unittest.TestCase):
    def test_small_numbers_are_too_close_to_call(self):
        def compare(a, b, n):
            return scorecards.compare(scorecards.wilson(a, n), scorecards.wilson(b, n))
        self.assertEqual(compare(7, 5, 8), 0)
        self.assertEqual(compare(28, 20, 32), 1)
        self.assertEqual(compare(2, 8, 8), -1)
        share, low, high = scorecards.wilson(8, 8)
        self.assertEqual((share, high), (1.0, 1.0))
        self.assertLess(low, .7)
        self.assertIsNone(scorecards.weigh({"coding": (3, 4)}, {"coding": .5, "tools": .5}))

    def test_roles(self):
        for text, role in (("Senior developer", "coder"), ("Team lead", "manager"), ("Copywriter", "writer"), ("QA", "reviewer"), ("Market research", "researcher"), ("", "assistant"), ("Cook", "assistant")):
            self.assertEqual(scorecards.role_of(text), role, text)


class ScoreCase(RuntimeCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cards = self.admin.scorecards
        self.cards.poll = 0.02

    async def begin(self, model="stub-model", expect=201, **more):
        return await self.call("POST", URL + "/run", {"provider_id": self.provider["id"], "model": model, **more}, expect=expect)

    async def finished(self, status="done", count=1):
        await wait_until(lambda: len(self.ctx.db.q("SELECT id FROM admin_scores WHERE status=?", (status,))) >= count, 20)

    def store(self, model, share, rounds=4, own="[]"):
        """A finished test, with this share of right answers in every kind."""
        results = [{"kind": kind, "title": "t", "own": False, "ok": n < share * 8 * rounds, "ms": 1000, "out": 50} for kind in tasks.KINDS for n in range(8 * rounds)]
        self.ctx.db.x("INSERT INTO admin_scores(provider_id, base_url, provider, model, status, version, rounds, total, own, results, facts, tokens_in, tokens_out, error, created_at, ended_at) "
                      "VALUES(?,?,'Stub',?,'done',1,?,?,?,?,'{}',0,0,'','2027-01-01T00:00:00Z','2027-01-01T00:00:00Z')",
                      (self.provider["id"], self.stub.base_url, model, rounds, len(results), own, json.dumps(results)))


class RunTests(ScoreCase):
    async def test_a_test_from_start_to_page(self):
        def reply(body):
            if body.get("tools") and "umbrella" in body["messages"][-1]["content"]:
                return {"tool_calls": [tool_call("get_weather", {"city": next(c for c in ("Lisbon", "Oslo", "Vienna", "Dublin") if c in body["messages"][-1]["content"])})]}
            return {"content": "My answer"}
        self.stub.script = [reply] * 60
        await self.call("POST", URL + "/tasks", {"name": "Greeting", "kind": "writing", "task": "Say it", "how": "exact", "answer": "my answer"}, expect=201)
        await self.begin()
        await self.begin(expect=409)
        await self.finished()
        data = await self.call("GET", URL)
        last = data["models"][0]["last"]
        self.assertEqual((last["done"], last["total"]), (tasks.PER_ROUND + 1,) * 2)
        self.assertEqual(last["kinds"]["writing"]["right"], 1)
        self.assertEqual((last["calls_right"], last["calls"]), (1, 6))
        detail = await self.call("GET", URL + "/model?provider_id=%d&model=stub-model" % self.provider["id"])
        self.assertEqual([r["title"] for r in detail["last"]["results"] if r["own"]], ["Greeting"])
        self.assertEqual(data["team"][0]["fit"]["label"], "poor")

    async def test_it_gives_way_to_a_program_and_can_be_stopped(self):
        hold = asyncio.Event()
        self.stub.script += [{"content": "x", "hold": hold, "mode": "sse"}]
        await self.say("work")
        await wait_until(lambda: self.ctx.runtime.is_working(self.pid) and self.stub.requests)
        await self.begin()
        await wait_until(lambda: self.cards._why, 5)
        self.assertEqual(len(self.stub.requests), 1)
        self.assertIn("no program is working", (await self.call("GET", URL))["active"][0]["waits"])
        await self.call("POST", URL + "/stop", {})
        await self.finished("stopped")
        hold.set()

    async def test_an_answer_that_was_cut_off_is_not_wrong(self):
        self.stub.script = [lambda body: {"content": "My ans", "finish": "length"}] * 60
        await self.begin()
        await self.finished()
        data = (await self.call("GET", URL))["models"][0]["last"]
        self.assertEqual((data["not_judged"], data["kinds"]["writing"]["count"]), (tasks.PER_ROUND, 0))
        self.assertIn("could be judged", self.cards.fit(self.provider["id"], "stub-model", "coder")["text"])

    async def test_a_provider_that_is_deleted_during_a_test(self):
        def reply(body):
            self.ctx.db.x("UPDATE providers SET base_url='http://127.0.0.1:1/v1'")
            return {"content": "My answer"}
        self.stub.script = [reply] * 60
        await self.begin()
        await self.finished("failed")
        self.assertEqual(len(self.stub.requests), 1)

    async def test_a_model_that_does_not_answer(self):
        self.stub.script = [{"status": 401, "error": "no"}] * 3
        await self.begin()
        await self.finished("failed")
        self.assertTrue(self.ctx.db.one("SELECT error FROM admin_scores")["error"])

    async def test_refusals(self):
        await self.begin(model="", expect=400)
        await self.begin(rounds=5, expect=400)
        await self.call("POST", URL + "/run", {"provider_id": 99, "model": "x"}, expect=404)
        for change in ({"kind": "x"}, {"how": "regex"}, {"answer": ""}):
            await self.call("POST", URL + "/tasks", {"name": "A", "kind": "writing", "task": "b", "answer": "c", **change}, expect=400)
        await self.call("DELETE", URL + "/tasks/9", expect=404)


class JudgementTests(ScoreCase):
    async def test_fit_and_best(self):
        number = self.provider["id"]
        self.assertEqual(self.cards.fit(number, "stub-model", "Developer")["label"], "unknown")
        self.store("good", .95)
        self.store("near", .9)
        self.store("bad", .6)
        self.store("awful", .2)
        self.assertEqual([self.cards.fit(number, m, "coder")["label"] for m in ("good", "near", "bad", "awful")], ["good", "good", "ok", "poor"])
        best = next(r for r in (await self.call("GET", URL))["roles"] if r["role"] == "coder")
        self.assertEqual((best["best"]["model"], best["close"]), ("good", ["near"]))

    async def test_a_warning_when_the_new_model_does_worse(self):
        self.cards._watch_models()
        self.store("stub-model", .95)
        self.store("new", .4)
        await self.call("PUT", self.url, {"model": "new"})
        self.cards._watch_models()
        found = (await self.call("GET", URL))["warnings"]
        self.assertEqual([w["program_id"] for w in found], [self.pid])
        await self.call("POST", URL + "/seen", {"program_id": self.pid})
        self.assertEqual((await self.call("GET", URL))["warnings"], [])
        self.store("new", .1)
        self.store("new", .9)
        self.store("new", .3)
        found = (await self.call("GET", URL))["warnings"][0]
        self.assertIn("did worse than in its test before", found["text"])
        await self.call("POST", URL + "/seen", {"test": found["test"]})
        self.assertEqual((await self.call("GET", URL))["warnings"], [])

    async def test_another_provider_with_the_same_number_gets_no_scores(self):
        self.store("stub-model", .95)
        self.ctx.db.x("UPDATE providers SET base_url='http://127.0.0.1:1/v1'")
        self.assertIsNone((await self.call("GET", URL))["models"][0]["last"])


if __name__ == "__main__":
    unittest.main()
