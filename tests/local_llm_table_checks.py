"""Invariants shared by the local-model tables (windows/local-llm-models.json and
mac/local-llm-models.json). Used by tests/test_windows_local_llm.py and tests/test_mac_local_llm.py.

The memory arithmetic is the same on both platforms (weights + attention cache + 1 GB runtime);
only where the memory comes from differs (a graphics card, or the Mac's unified memory).
"""
from __future__ import annotations

import datetime
import json
import re
from pathlib import Path

TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*:[a-z0-9][A-Za-z0-9._-]*$")
OVERHEAD_GB = 1.0
# f16 K+V bytes per token = 2 * layers * kv_heads * head_dim * 2 (published configs; gpt-oss counted
# as if every layer kept the full context, although half of them use a 128-token window)
KV_BYTES_PER_TOKEN = {
    "qwen3:4b": 2 * 36 * 8 * 128 * 2,       # head_dim 128 (set explicitly, not hidden/heads = 80)
    "qwen3:8b": 2 * 36 * 8 * 128 * 2,
    "qwen3:14b": 2 * 40 * 8 * 128 * 2,
    "qwen3:30b": 2 * 48 * 4 * 128 * 2,
    "qwen3:32b": 2 * 64 * 8 * 128 * 2,
    "llama3.2:3b": 2 * 28 * 8 * 128 * 2,
    "llama3.1:8b": 2 * 32 * 8 * 128 * 2,
    "mistral-small3.2:24b": 2 * 40 * 8 * 128 * 2,
    "gpt-oss:20b": 2 * 24 * 8 * 64 * 2,
}


def load(path: Path) -> dict:
    raw = path.read_bytes()
    assert all(b < 128 for b in raw), "%s: ASCII only" % path
    return json.loads(raw.decode("ascii"))


def models(table):
    for tier in table["tiers"]:
        for model in tier["models"]:
            yield tier, model


def check_common(tc, table: dict, *, ram_tier_key: str | None = None) -> None:
    """Run every shared invariant against one table (tc is a unittest.TestCase)."""
    tc.assertEqual(table["schema"], 1)
    checked = datetime.date.fromisoformat(table["checked"])
    tc.assertGreaterEqual(checked, datetime.date(2026, 12, 1))
    tc.assertLessEqual(checked, datetime.date.today() + datetime.timedelta(days=1))
    tc.assertIn("ollama.com/library", table["source"])
    tc.assertEqual(table["ollama"]["port"], 11434)
    tc.assertTrue(table["ollama"]["download_url"].startswith("https://ollama.com/"))
    for key in ("memory_model", "how_to_update"):
        tc.assertGreater(len(table[key]), 40)

    tiers = table["tiers"]
    ids = [t["id"] for t in tiers]
    tc.assertEqual(len(ids), len(set(ids)))
    minimums = [t["min_usable_gpu_gb"] for t in tiers]
    tc.assertEqual(minimums, sorted(minimums))
    tc.assertEqual(len(minimums), len(set(minimums)), "two tiers with the same threshold")
    for tier in tiers:
        for key in ("label", "summary"):
            tc.assertGreater(len(tier[key]), 10, tier["id"])
        tc.assertIsInstance(tier["below_floor"], bool)
        tc.assertTrue(1 <= len(tier["models"]) <= 3, tier["id"])
        tags = [m["tag"] for m in tier["models"]]
        tc.assertEqual(len(tags), len(set(tags)), tier["id"])

    floor = table["floor"]
    tc.assertGreaterEqual(floor["min_usable_gpu_gb"], 5)
    for word in ("too slow", "unreliable", "cloud", "company"):
        tc.assertIn(word, floor["message"])
    flags = [t["below_floor"] for t in tiers]
    tc.assertEqual(flags, sorted(flags, reverse=True))
    tc.assertTrue(flags[0])
    tc.assertFalse(flags[-1])
    for tier in tiers:
        tc.assertEqual(tier["below_floor"], tier["min_usable_gpu_gb"] < floor["min_usable_gpu_gb"], tier["id"])

    facts = {}
    for tier, model in models(table):
        tag = model["tag"]
        where = "%s in %s" % (tag, tier["id"])
        tc.assertIs(model["tools"], True, where)
        tc.assertIsInstance(model["vision"], bool)
        tc.assertRegex(tag, TAG_RE)
        tc.assertFalse(tag.endswith(":latest"), tag)
        tc.assertNotIn("cloud", tag)
        tc.assertEqual(model["library_url"], "https://ollama.com/library/" + tag.split(":")[0])
        tc.assertGreater(len(model["note"]), 30, tag)
        tc.assertTrue(0.3 <= model["download_gb"] <= 60, where)
        tc.assertTrue(8192 <= model["context_tokens"] <= 262144, where)
        tc.assertLessEqual(model["context_tokens"], model["max_context_tokens"], where)
        tc.assertTrue(1024 <= model["max_output_tokens"] <= model["context_tokens"] // 2, where)
        lower = model["download_gb"] + OVERHEAD_GB + 0.04 * model["context_tokens"] / 1000
        tc.assertGreaterEqual(model["est_memory_gb"], round(lower, 1) - 0.05, where)
        if tag in KV_BYTES_PER_TOKEN:
            exact = model["download_gb"] + OVERHEAD_GB + KV_BYTES_PER_TOKEN[tag] * model["context_tokens"] / 1e9
            tc.assertGreaterEqual(model["est_memory_gb"], exact - 0.05, where)
        tc.assertLessEqual(model["est_memory_gb"],
                           model["download_gb"] + OVERHEAD_GB + 0.4 * model["context_tokens"] / 1000 + 0.5, where)
        if tier["min_usable_gpu_gb"] > 0:
            tc.assertLessEqual(model["est_memory_gb"], tier["min_usable_gpu_gb"], where)
        elif ram_tier_key:
            tc.assertLessEqual(model["est_memory_gb"], tier[ram_tier_key] / 2, where)
        seen = facts.setdefault(tag, model)
        for key in ("download_gb", "max_context_tokens", "tools", "vision", "library_url"):
            tc.assertEqual(seen[key], model[key], "%s: %s" % (tag, key))
    tc.assertTrue(any(m["vision"] for _, m in models(table)), "no vision model at all")

    above = [t for t in tiers if t["min_usable_gpu_gb"] > 0 and not t["below_floor"]]
    tc.assertGreaterEqual(above[-1]["models"][0]["context_tokens"], above[0]["models"][0]["context_tokens"])
    tc.assertGreaterEqual(above[-1]["models"][0]["download_gb"], above[0]["models"][0]["download_gb"])
