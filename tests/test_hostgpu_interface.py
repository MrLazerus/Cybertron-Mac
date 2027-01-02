"""common/cybertron_common/hostgpu.py (SPEC section 14): the rules both sides of "Use GPU" share."""
from __future__ import annotations

import io
import json
import unittest
from pathlib import Path

from cybertron_common import hostgpu as H

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "hostgpu.json").read_text("utf-8"))
DEVICE = {"name": "Example GPU", "memory_gb": 32, "gpu_cores": 19}


def shake(**changes):
    values = dict(state="on", reason="", backend="mac-mlx", device=DEVICE, capabilities={"lora": True, "pause_resume": True},
                  tools=list(H.TOOLS), checked={"passed": True, "at": "2027-01-01T00:00:00Z"}, packages={"mlx": "0.0"},
                  session="s1")
    return H.handshake(**{**values, **changes})


class ToolTests(unittest.TestCase):
    TRAIN = {"model": "m", "dataset": "d", "name": "n"}

    def bad(self, tool, arguments, words=""):
        with self.assertRaises(H.HostGpuError) as caught:
            H.check_arguments(tool, arguments)
        self.assertIn(words, str(caught.exception))

    def test_names(self):
        self.assertTrue(all(name.startswith("gpu_") for name in H.TOOLS))
        self.assertFalse([name for name in H.TOOLS if "infer" in name])
        self.assertEqual(set(H.FREE_TOOLS) | set(H.ASKING_TOOLS), set(H.TOOLS))
        self.assertEqual(H.FREE_TOOLS, ("gpu_capabilities", "gpu_workspace_list", "gpu_job_status", "gpu_job_cancel"))
        self.assertFalse([name for name in H.BACKENDS if "directml" in name])

    def test_defaults(self):
        self.assertEqual(H.check_arguments("gpu_lora_train", self.TRAIN), {
            **self.TRAIN, "iters": 600, "batch_size": 1, "num_layers": 16, "rank": 8, "learning_rate": 1e-5,
            "max_seq_length": 1024})
        self.assertEqual(H.check_arguments("gpu_capabilities", {}), {})

    def test_bounds(self):
        for key, low, high in (("iters", 1, 5000), ("batch_size", 1, 4), ("num_layers", 1, 32),
                               ("learning_rate", 1e-6, 1e-3), ("max_seq_length", 128, 4096)):
            for value in (low, high):
                self.assertEqual(H.check_arguments("gpu_lora_train", {**self.TRAIN, key: value})[key], value)
            for value in (low / 2 if key == "learning_rate" else low - 1, high * 2, float("nan"), float("inf"), "1", True, [1]):
                with self.subTest(key=key, value=value):
                    self.bad("gpu_lora_train", {**self.TRAIN, key: value}, key)
        self.bad("gpu_lora_train", {**self.TRAIN, "iters": 1.5}, "whole number")
        for rank in (4, 8, 16, 32):
            H.check_arguments("gpu_lora_train", {**self.TRAIN, "rank": rank})
        for rank in (5, 64, "8", True):
            self.bad("gpu_lora_train", {**self.TRAIN, "rank": rank}, "rank")

    def test_strict(self):
        self.bad("gpu_lora_train", {**self.TRAIN, "command": "x"}, "does not take")
        self.bad("gpu_lora_train", {"model": "m"}, "missing")
        self.bad("gpu_lora_train", [], "object")
        self.bad("gpu_shell", {}, "no such")
        for name in ("", "../x", "a/b", "A", "-x", ".x", "a" * 65, "a\n", "é", 7):
            self.bad("gpu_job_status", {"job": name}, "job")
        for path in ("", "/etc/passwd", "~/x", "a/../b", "..", "a\0b", "a\nb", "x" * 501):
            self.bad("gpu_dataset_upload", {"name": "d", "path": path}, "path")
        self.assertEqual(H.check_arguments("gpu_dataset_upload", {"name": "d", "path": "data/é x.jsonl"})["path"], "data/é x.jsonl")

    def test_schemas_say_the_same(self):
        for name, entry in H.TOOLS.items():
            schema = H.tool_schema(name)
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(set(schema["properties"]), set(entry["fields"]))
            self.assertNotRegex(json.dumps(schema) + entry["text"], r"\b(?:bridge|grid|VM|Lima|socket)\b")


class DigestTests(unittest.TestCase):
    def test_the_tools_of_this_version(self):
        """A change of a tool has to be a decision: an older host service would refuse the changed one."""
        self.assertEqual(H.tool_digests(), FIXTURES["tool_digests"])

    def test_params(self):
        base = ("gpu_fuse", {"model": "m", "adapter": "a", "name": "n"}, "nova", "2027", "mac-mlx", "Example GPU")
        digest = H.params_digest(*base)
        self.assertEqual(digest, H.params_digest(*base))
        for index, other in ((0, "gpu_quantize"), (1, {"model": "m", "adapter": "b", "name": "n"}), (2, "echo"),
                             (3, "2028"), (4, "none"), (5, "Other")):
            self.assertNotEqual(digest, H.params_digest(*base[:index], other, *base[index + 1:]))

    def test_the_path_stays_in_the_grid(self):
        content = {"size": 3, "sha256": "a" * 64}
        self.assertEqual(H.host_arguments("gpu_dataset_upload", {"path": "secret/x.jsonl", "name": "d"}, content),
                         {"name": "d", **content})
        self.assertEqual(H.host_arguments("gpu_artifact_fetch", {"artifact": "a", "file": "f", "path": "p"}),
                         {"artifact": "a", "file": "f"})
        for content in (None, {}, {"size": -1, "sha256": "a" * 64}, {"size": 1, "sha256": "x"}):
            with self.assertRaises(H.HostGpuError):
                H.host_arguments("gpu_dataset_upload", {"path": "x", "name": "d"}, content)


class HandshakeTests(unittest.TestCase):
    def test_good(self):
        data = shake()
        self.assertEqual(H.check_handshake(json.loads(json.dumps(data))), data)
        self.assertEqual(H.usable_tools(data), list(H.TOOLS))
        self.assertIs(data["capabilities"]["gguf"], False)          # not supported is false, never missing
        self.assertEqual((data["capabilities"]["checkpoint"], data["preview"]), ("adapter", False))
        self.assertTrue(shake(backend="windows-cuda-wsl")["preview"])

    def test_reason(self):
        self.assertEqual(shake(reason="x")["reason"], "")
        with self.assertRaises(H.HostGpuError):
            shake(state="paused")

    def test_versions(self):
        data = {**shake(), "version": "1.7", "something_new": {"path": "/Users/x"}}
        self.assertNotIn("something_new", H.check_handshake(data))
        for version in ("2.0", "0.9", "1", "1.0.0", None):
            with self.assertRaises(H.HostGpuError):
                H.check_handshake({**shake(), "version": version})

    def test_a_changed_tool_is_left_out(self):
        data = shake()
        data["tool_digests"]["gpu_fuse"] = "0" * 64
        self.assertNotIn("gpu_fuse", H.usable_tools(data))

    def test_nothing_private(self):
        for secret in ("/Users/somebody/x", "/private/var/x", "C:\\Users\\x", "ab" * 32):
            for changes in ({"device": {**DEVICE, "name": secret}}, {"state": "off", "reason": "No: " + secret},
                            {"packages": {"mlx": secret}}):
                with self.subTest(changes), self.assertRaises(H.HostGpuError):
                    shake(**changes)

    def test_damaged(self):
        for key, value in (("state", "great"), ("backend", "directml"), ("tools", "x"), ("limits", []), ("session", "")):
            with self.assertRaises(H.HostGpuError):
                H.check_handshake({**shake(), key: value})
        with self.assertRaises(H.HostGpuError):
            H.check_handshake({**shake(), "capabilities": {**shake()["capabilities"], "inference": True}})

    def test_clean_text(self):
        text = H.clean_text("\x1b[31mError\x1b[0m in /Users/sam/x y/file.py: Sam said\0 \"C:\\Users\\sam\\b\" 3/4", user="sam")
        self.assertNotIn("sam", text.lower())
        self.assertNotIn("\x1b", text)
        self.assertNotIn("file.py", text)
        self.assertEqual(len(H.clean_text("x" * 9000)), 2000)


class SizingTests(unittest.TestCase):
    def test_more_needs_more(self):
        base = dict(billions=8, bits=4, gpu_cores=19, batch_size=1, max_seq_length=1024, num_layers=16, iters=600)
        one = H.estimate("gpu_lora_train", **base)
        for key, value in (("billions", 14), ("bits", 8), ("batch_size", 4), ("max_seq_length", 4096), ("num_layers", 32)):
            self.assertGreater(H.estimate("gpu_lora_train", **{**base, key: value})["memory_gb"], one["memory_gb"], key)
        self.assertGreater(H.estimate("gpu_lora_train", **{**base, "iters": 5000})["minutes"], one["minutes"])
        self.assertEqual(H.estimate("gpu_lora_train", **base, measured={"peak_memory_gb": 12, "seconds_per_1000_tokens": 1})["memory_gb"], 12)

    def test_largest_model(self):
        self.assertEqual(H.largest_model(8), 0)
        sizes = [H.largest_model(memory) for memory in (16, 24, 32, 64, 128)]
        self.assertEqual(sizes, sorted(sizes))
        self.assertGreater(sizes[0], 0)
        self.assertEqual(sizes[3], sizes[4])        # the limit of 24 GB

    def test_the_guide_fits(self):
        for memory in (16, 32, 64):
            guide = H.guide({"memory_gb": memory, "gpu_cores": 10})
            self.assertTrue(guide["sizing"])
            for row in guide["sizing"]:
                self.assertLessEqual(row["memory_gb"], H.memory_limit_gb(memory))
        self.assertEqual(H.guide({"memory_gb": 2})["sizing"], [])


class DatasetTests(unittest.TestCase):
    """The details are in test_hostgpu_datasets.py, which looks at the same function through the host's module."""

    def test_the_one_check(self):
        raw, seen = b'{"text": "a"}\n{"text": "b"}', []
        self.assertEqual(H.check_dataset(io.BytesIO(raw), len(raw), lambda *line: seen.append(line)), {"lines": 2, "form": "text"})
        self.assertEqual(seen, [(1, '{"text": "a"}\n', {"text": "a"}), (2, '{"text": "b"}', {"text": "b"})])
        with self.assertRaisesRegex(H.HostGpuError, "Line 2 of the dataset is empty"):
            H.check_dataset(io.BytesIO(b'{"text": "a"}\n \n'), 16)
        with self.assertRaisesRegex(H.HostGpuError, "larger than"):
            H.check_dataset(io.BytesIO(raw), (H.LIMITS["dataset_mb"] + 1) * H.MB)


class RequestTests(unittest.TestCase):
    def test_forms(self):
        self.assertEqual({line.split(" ")[0] for line in FIXTURES["requests"]}, set(H.REQUESTS))
        for line in FIXTURES["requests"]:
            self.assertEqual(" ".join([(answer := H.parse_request(line))[0], *answer[1]]), line)
            self.assertLessEqual(len(line), H.REQUEST_BYTES)
        for line in FIXTURES["not_requests"]:
            with self.subTest(line), self.assertRaises(H.HostGpuError):
                H.parse_request(line)
        with self.assertRaises(H.HostGpuError):
            H.make_request("off", "x")

    def test_offer(self):
        raw = json.dumps(FIXTURES["offer"]).encode()
        offer, digest = H.check_offer(raw)
        self.assertEqual((offer, digest), (FIXTURES["offer"], H.sha256(raw)))
        for changes in ({"more": 1}, {"format": 2}, {"backend": "x"}, {"verbs": ["shell"]}, {"device": {}},
                        {"install": [{"name": "x", "title": "<b>", "version": "1", "size_mb": 1}]},
                        {"install": [{"name": "x", "title": "x", "version": "1", "size_mb": True}]}, {"installed": 1}):
            with self.subTest(changes), self.assertRaises(H.HostGpuError):
                H.check_offer(json.dumps({**FIXTURES["offer"], **changes}).encode())
        for raw in (b"", b"[]", b"\xff", b"{" * 10, b" " * (H.OFFER_BYTES + 1)):
            with self.assertRaises(H.HostGpuError):
                H.check_offer(raw)

    def test_progress(self):
        good = FIXTURES["progress"]
        self.assertEqual(H.check_progress(json.dumps(good).encode())["phase"], good["phase"])
        self.assertEqual(H.check_progress(json.dumps({**good, "detail": "in /Users/x/y"}).encode())["detail"], "in [path]")
        for changes in ({"phase": "x"}, {"failure": 1}, {"request": "x"}, {"done": -1}, {"more": ""}):
            with self.assertRaises(H.HostGpuError):
                H.check_progress(json.dumps({**good, **changes}).encode())

    def test_failures(self):
        """A word this version does not know still says that it failed, and a known sentence behind "other" gets its own word."""
        def told(failure, detail=""):
            return H.check_progress(json.dumps({**FIXTURES["progress"], "phase": "failed", "failure": failure, "detail": detail}).encode())["failure"]
        self.assertEqual([told(word) for word in ("disk", "a-new-word", "")], ["disk", "other", ""])
        self.assertEqual(told("other", "A GPU job is running. Add the converter when it is done."), "job")
        self.assertEqual(told("other", "Something nobody has thought of."), "other")
        self.assertEqual([word for _, word in H._REASONS if word not in H.FAILURES], [])
        for text in H.FAILURES.values():
            self.assertNotRegex(text, r"\b(?:bridge|grid|VM|Lima|socket)\b")


class LinkTests(unittest.TestCase):
    KEY = b"k" * 32

    def pair(self, key=None, nonces=("aa", "bb")):
        return H.Seal(self.KEY, "server", "aa", "bb"), H.Seal(key or self.KEY, "host", *nonces)

    def read(self, message, seal):
        line, _, body = message.partition(b"\n")
        return seal.open(H.parse_head(line + b"\n"), body)

    def test_both_ways(self):
        server, host = self.pair()
        for number in range(3):
            self.assertEqual(self.read(server.seal({"verb": "state", "n": number}, b"body\n"), host)["n"], number)
            self.assertEqual(self.read(host.seal({"ok": True}), server), {"ok": True})

    def refused(self, message, seal):
        with self.assertRaises(H.HostGpuError):
            self.read(message, seal)

    def test_refused(self):
        content = {"verb": "state"}
        self.refused(self.pair()[0].seal(content), self.pair(key=b"x" * 32)[1])
        self.refused(self.pair()[0].seal(content), self.pair(nonces=("aa", "bc"))[1])
        self.refused(self.pair()[0].seal(content), self.pair(nonces=("a", "abb"))[1])
        self.refused(self.pair()[0].seal(content, b"one").replace(b"\none", b"\ntwo"), self.pair()[1])
        self.refused(self.pair()[0].seal(content).replace(b"state", b"pause"), self.pair()[1])
        self.refused(self.pair()[0].seal(content), self.pair()[0])          # an answer is not a question
        server, host = self.pair()
        first = server.seal(content)
        self.refused(server.seal(content), host)                            # one is missing
        self.read(first, host)
        self.refused(first, host)                                           # the same one again

    def test_heads(self):
        for line in (b"", b"{}\n", b"[]\n", b"x\n", b'{"n":0,"content":{},"size":-1,"mac":""}\n',
                     b'{"n":true,"content":{},"size":0,"mac":""}\n', b'{"n":0,"content":{},"size":99999999,"mac":""}\n',
                     b'{"n":0,"content":{},"size":0,"mac":""}', b" " * H.HEAD_BYTES + b"\n"):
            with self.assertRaises(H.HostGpuError):
                H.parse_head(line)
        self.refused(b'{"n":0,"content":{},"size":0,"mac":7}\n', self.pair()[1])

    def test_hello(self):
        one = H.hello_mac(self.KEY, "server", "aa", "bb")
        self.assertTrue(H.same(one, H.hello_mac(self.KEY, "server", "aa", "bb")))
        for arguments in ((self.KEY, "host", "aa", "bb"), (b"x" * 32, "server", "aa", "bb"), (self.KEY, "server", "a", "abb")):
            self.assertFalse(H.same(one, H.hello_mac(*arguments)))
        self.assertFalse(H.same(None, one))

    def test_verbs(self):
        for verb in ("on", "clear_halt", "install", "shell"):
            self.assertNotIn(verb, H.LINK_VERBS)
        self.assertEqual(H.check_verb({"verb": "job", "program": "p", "job": "j"}), ("job", {"program": "p", "job": "j"}))
        for content in ({}, {"verb": "on"}, {"verb": ["state"]}, {"verb": "pause", "job": "j"}, {"verb": "job", "program": "p"},
                        {"verb": "job", "program": "../p", "job": "j"}, {"verb": "job", "program": "", "job": "j"}):
            with self.subTest(content), self.assertRaises(H.HostGpuError):
                H.check_verb(content)
        H.check_verb({"verb": "cancel_all", "program": ""})
        H.check_verb({"verb": "workspace", "program": "p", "created": "2027-01-01T00:00:00Z"})
        with self.assertRaises(H.HostGpuError):
            H.check_verb({"verb": "workspace", "program": "p"})         # whose? a new program can have the name of an old one


if __name__ == "__main__":
    unittest.main()
