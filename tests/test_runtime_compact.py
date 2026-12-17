"""compact.py: token estimates, transcript repair, clipping, safe splitting, summarising."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402

from cybertron import compact  # noqa: E402


def user(text):
    return {"role": "user", "content": text}


def assistant(text="", calls=()):
    msg = {"role": "assistant", "content": text}
    if calls:
        msg["tool_calls"] = [{"id": cid, "type": "function", "function": {"name": "shell_exec", "arguments": "{}"}}
                             for cid in calls]
    return msg


def tool(cid, text="ok"):
    return {"role": "tool", "tool_call_id": cid, "content": text}


def long_transcript(turns=12, result_chars=3000):
    msgs = []
    for t in range(turns):
        msgs.append(user("request %d " % t + "u" * 200))
        msgs.append(assistant("working %d" % t, ["a%d" % t, "b%d" % t]))
        msgs.append(tool("a%d" % t, "A%d " % t + "x" * result_chars))
        msgs.append(tool("b%d" % t, "B%d " % t + "y" * result_chars))
        msgs.append(assistant("", ["c%d" % t]))
        msgs.append(tool("c%d" % t, "C%d " % t + "z" * result_chars))
        msgs.append(assistant("finished %d" % t))
    return msgs


class EstimateTests(unittest.TestCase):
    def test_chars_over_three_and_a_half(self):
        self.assertEqual(compact.estimate_tokens("x" * 350), 101)
        msgs = [user("x" * 700)]
        self.assertAlmostEqual(compact.estimate_tokens(msgs), (700 + 16) / 3.5, delta=2)
        with_reasoning = [dict(assistant("abc", ["c1"]), reasoning_content="r" * 350)]
        self.assertGreater(compact.estimate_tokens(with_reasoning), 100)
        image = [{"role": "user", "content": [{"type": "text", "text": "shot"},
                                              {"type": "image_url", "image_url": {"url": "data:..."}}]}]
        self.assertGreater(compact.estimate_tokens(image), compact.IMAGE_TOKENS)
        self.assertGreater(compact.estimate_tokens([{"type": "function", "function": {"name": "x"}}]), 5)


class SanitizeTests(unittest.TestCase):
    def test_valid_transcript_is_untouched(self):
        msgs = long_transcript(3)
        self.assertEqual(compact.sanitize(msgs), msgs)

    def test_missing_results_are_synthesised_in_call_order(self):
        msgs = [user("go"), assistant("", ["a", "b", "c"]), tool("b", "B"), user("next")]
        out = compact.sanitize(msgs)
        S.assert_valid_transcript(out)
        self.assertEqual([m.get("tool_call_id") for m in out[2:5]], ["a", "b", "c"])
        self.assertEqual(out[3]["content"], "B")
        self.assertEqual(out[2]["content"], compact.INTERRUPTED_RESULT)
        self.assertEqual(out[5], user("next"))

    def test_orphans_duplicates_and_empty_assistants_dropped(self):
        msgs = [tool("zzz"), user("go"), assistant(""), assistant("", ["a"]), tool("a", "1"), tool("a", "dup"),
                tool("other"), assistant("done")]
        out = compact.sanitize(msgs)
        S.assert_valid_transcript(out)
        self.assertEqual([m["role"] for m in out], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(out[2]["content"], "1")

    def test_dangling_call_ids(self):
        self.assertEqual(compact.dangling_call_ids([user("x"), assistant("", ["a", "b"]), tool("a")]), ["b"])
        self.assertEqual(compact.dangling_call_ids([user("x"), assistant("", ["a", "b"])]), ["a", "b"])
        self.assertEqual(compact.dangling_call_ids([user("x"), assistant("", ["a"]), tool("a")]), [])
        self.assertEqual(compact.dangling_call_ids([assistant("", ["a"]), tool("a"), user("later")]), [])
        self.assertEqual(compact.dangling_call_ids([]), [])


class ClipTests(unittest.TestCase):
    def test_clip_text_keeps_head_and_tail(self):
        text = "HEAD" + "m" * 10000 + "TAIL"
        out = compact.clip_text(text, 2000)
        self.assertTrue(out.startswith("HEAD") and out.endswith("TAIL"))
        self.assertLess(len(out), 2100)
        self.assertIn("clipped", out)
        self.assertEqual(compact.clip_text("short", 2000), "short")

    def test_only_old_tool_results_are_clipped(self):
        msgs = long_transcript(3)
        out, changed = compact.clip_tool_results(msgs)
        self.assertTrue(changed)
        for index, (before, after) in enumerate(zip(msgs, out)):
            if index in changed:
                self.assertEqual(after["role"], "tool")
                self.assertLess(len(after["content"]), 2100)
                self.assertEqual(after["tool_call_id"], before["tool_call_id"])
            else:
                self.assertIs(after, before)
        self.assertTrue(all(i < len(msgs) - compact.CLIP_KEEP_RECENT for i in changed))
        self.assertEqual(len(msgs[2]["content"]), 3003)        # input not mutated


class SplitTests(unittest.TestCase):
    def test_never_splits_a_tool_group(self):
        msgs = long_transcript(8)
        for keep in (1, 50, 400, 900, 1500, 3000, 6000, 10 ** 6):
            split = compact.choose_split(msgs, keep)
            if split == 0:
                continue
            self.assertTrue(0 < split < len(msgs), keep)
            self.assertNotEqual(msgs[split]["role"], "tool", "keep=%d split=%d" % (keep, split))
            S.assert_valid_transcript(msgs[:split])
            S.assert_valid_transcript(msgs[split:])

    def test_everything_fits_keeps_all_but_first(self):
        msgs = long_transcript(2)
        self.assertEqual(compact.choose_split(msgs, 10 ** 9), 1)

    def test_tail_is_one_big_group(self):
        msgs = [user("go"), assistant("", ["a", "b"]), tool("a", "x" * 9000), tool("b", "y" * 9000)]
        split = compact.choose_split(msgs, 10)
        self.assertEqual(split, 1)
        self.assertEqual(compact.choose_split([user("a"), user("b")], 10), 0)


class CompactTests(unittest.IsolatedAsyncioTestCase):
    async def test_under_budget_is_a_no_op(self):
        msgs = long_transcript(2)

        async def never(_):
            raise AssertionError("must not summarise")

        out, action = await compact.compact(msgs, 100000, never)
        self.assertIs(out, msgs)
        self.assertEqual(action, "none")

    async def test_clipping_alone_can_be_enough(self):
        msgs = long_transcript(6)            # ~57k chars ≈ 16k tokens
        calls = []

        async def summarize(request):
            calls.append(request)
            return "summary"

        out, action = await compact.compact(msgs, 20000, summarize)
        self.assertEqual(action, "clipped")
        self.assertEqual(calls, [])
        self.assertEqual(len(out), len(msgs))
        S.assert_valid_transcript(out)
        self.assertLess(compact.estimate_tokens(out), 20000 * compact.COMPACT_AT)

    async def test_summarises_and_keeps_tool_pairs_intact(self):
        msgs = long_transcript(12)
        requests = []

        async def summarize(request):
            requests.append(request)
            return "  The user asked for requests 0-9; all finished.  "

        for context in (3000, 6000, 12000):
            out, action = await compact.compact(msgs, context, summarize)
            self.assertEqual(action, "summarized", context)
            self.assertTrue(out[0]["_summary"])
            self.assertEqual(out[0]["role"], "user")
            self.assertIn("requests 0-9", out[0]["content"])
            self.assertTrue(out[0]["content"].startswith(compact.SUMMARY_TAG))
            S.assert_valid_transcript(out)
            self.assertEqual(compact.sanitize(out), out)
            self.assertLess(len(out), len(msgs))
            # The newest turn survives verbatim.
            self.assertEqual(out[-1], msgs[-1])
            self.assertLess(compact.estimate_tokens(out), context)
        request = requests[0]
        self.assertEqual([m["role"] for m in request], ["system", "user"])
        self.assertIn("<transcript>", request[1]["content"])
        self.assertIn("request 0", request[1]["content"])
        self.assertIn("→ tool call shell_exec", request[1]["content"])

    async def test_previous_summary_is_folded_into_the_next(self):
        seen = []

        async def summarize(request):
            seen.append(request[1]["content"])
            return "second summary"

        msgs = [compact.summary_message("first summary: user wants X")] + long_transcript(10)
        out, action = await compact.compact(msgs, 6000, summarize)
        self.assertEqual(action, "summarized")
        self.assertIn("EARLIER SUMMARY", seen[0])
        self.assertIn("first summary: user wants X", seen[0])
        self.assertEqual(sum(1 for m in out if m.get("_summary")), 1)

    async def test_summariser_failure_falls_back_to_digest(self):
        async def broken(_):
            raise RuntimeError("endpoint down")

        msgs = long_transcript(10)
        out, action = await compact.compact(msgs, 6000, broken)
        self.assertEqual(action, "summarized")
        self.assertIn("The user said: request 0", out[0]["content"])
        self.assertIn("Tools used so far: shell_exec", out[0]["content"])
        S.assert_valid_transcript(out)

        async def empty(_):
            return "   "

        out, action = await compact.compact(msgs, 6000, empty)
        self.assertIn("The user said", out[0]["content"])

    async def test_private_keys_survive(self):
        msgs = long_transcript(10)
        msgs[-2]["_image_msg"] = 42

        async def summarize(_):
            return "s"

        out, _ = await compact.compact(msgs, 6000, summarize)
        self.assertEqual(out[-2].get("_image_msg"), 42)

    async def test_huge_recent_tool_result_is_cut_down(self):
        msgs = [user("go"), assistant("", ["a"]), tool("a", "q" * 200000), assistant("ok"), user("again"),
                assistant("", ["b"]), tool("b", "w" * 200000)]

        async def summarize(_):
            return "s"

        out, action = await compact.compact(msgs, 8000, summarize)
        self.assertEqual(action, "summarized")
        S.assert_valid_transcript(out)
        self.assertLess(compact.estimate_tokens(out), 8000)


if __name__ == "__main__":
    unittest.main()
