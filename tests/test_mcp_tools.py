"""cybertron/mcp.py without I/O: function names for MCP tools, schema and size caps, the per-program
tool list, result formatting, secret scrubbing."""

from __future__ import annotations

import json
import unittest

from cybertron import mcp


def tool(name, description="d", schema=None):
    return {"name": name, "description": description, "inputSchema": schema or {"type": "object"}}


def server(rid, name, tools, scope="program", disabled=()):
    cached, _ = mcp.sanitize_tools([tool(t) if isinstance(t, str) else t for t in tools])
    return {"id": rid, "name": name, "scope": scope, "tools": cached, "disabled": list(disabled)}


class NamingTests(unittest.TestCase):
    def test_slug_from_resource_name(self):
        self.assertEqual(mcp.server_slug("GitHub"), "github")
        self.assertEqual(mcp.server_slug("  My Böse / Server!! "), "my_b_se_server")
        self.assertEqual(mcp.server_slug("!!!"), "server")
        self.assertEqual(mcp.server_slug(""), "server")
        long = mcp.server_slug("x" * 80)
        self.assertEqual(len(long), mcp.SLUG_MAX)
        self.assertNotIn("__", mcp.server_slug("a -- b __ c"))

    def test_plain_names(self):
        names = mcp.exposed_names("github", ["create_issue", "list-repos", "getUser"])
        self.assertEqual(names, {"create_issue": "mcp__github__create_issue", "list-repos": "mcp__github__list-repos",
                                 "getUser": "mcp__github__getUser"})

    def test_sanitised_names_and_collisions_get_a_stable_hash(self):
        names = mcp.exposed_names("srv", ["admin.tools.list", "a b", "a_b", "a.b", "ok"])
        self.assertEqual(names["admin.tools.list"], "mcp__srv__admin_tools_list")
        self.assertEqual(names["ok"], "mcp__srv__ok")
        clash = [names["a b"], names["a_b"], names["a.b"]]
        self.assertEqual(len(set(clash)), 3)
        for value in clash:
            self.assertRegex(value, r"^mcp__srv__a_b_[0-9a-f]{8}$")
        # stable: the same input gives the same names, whatever the order
        again = mcp.exposed_names("srv", ["ok", "a.b", "a_b", "a b", "admin.tools.list"])
        self.assertEqual(again, names)

    def test_overflow_is_shortened_with_a_hash(self):
        long_a = "t" * 100 + "a"
        long_b = "t" * 100 + "b"
        names = mcp.exposed_names("a_rather_long_server_slug", [long_a, long_b, "x" * 128])
        self.assertEqual(len(set(names.values())), 3)
        for value in names.values():
            self.assertLessEqual(len(value), 64)
            self.assertRegex(value, mcp.TOOL_NAME_RE)
            self.assertTrue(value.startswith("mcp__a_rather_long_server_slug__"))
        self.assertEqual(names, mcp.exposed_names("a_rather_long_server_slug", [long_a, long_b, "x" * 128]))

    def test_every_name_matches_the_provider_pattern(self):
        weird = ["", "é", "a/b", "a\\b", "x" * 128, "sp ace", "dot.dot", "UPPER", "-", "_"]
        names = mcp.exposed_names("s", [n for n in weird if n])
        for value in names.values():
            self.assertRegex(value, r"^[a-zA-Z0-9_-]{1,64}$")

    def test_slug_clash_between_servers(self):
        servers = [server(5, "GitHub", ["a"]), server(9, "github", ["a"], scope="shared"), server(7, "Git Hub", ["a"])]
        slugs = mcp.assign_slugs(servers)
        self.assertEqual(slugs[9], "github")                    # the shared one chooses first
        self.assertRegex(slugs[5], r"^github_[0-9a-f]{4}$")
        self.assertEqual(slugs[7], "git_hub")
        self.assertEqual(slugs, mcp.assign_slugs(list(reversed(servers))))
        built = mcp.build_toolset(servers)
        self.assertEqual(len(built.refs), 3)
        self.assertEqual(built.refs["mcp__github__a"], mcp.ToolRef(9, "github", "a", "shared"))
        self.assertEqual(built.refs["mcp__%s__a" % slugs[5]].resource_id, 5)


class SchemaTests(unittest.TestCase):
    def test_object_schema_passes_through(self):
        schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"],
                  "$schema": "http://json-schema.org/draft-07/schema#"}
        out, note = mcp.clean_schema(schema)
        self.assertEqual((out, note), ({k: v for k, v in schema.items() if k != "$schema"}, ""))
        self.assertIsNot(out, schema)

    def test_root_keywords_providers_refuse_give_a_permissive_schema(self):
        for key, value in (("anyOf", [{"type": "object"}, {"type": "object"}]), ("oneOf", [{"type": "object"}]),
                           ("allOf", [{"type": "object"}]), ("not", {"type": "string"}), ("enum", [{}]),
                           ("$ref", "#/$defs/Args")):
            with self.subTest(key=key):
                for schema in ({key: value}, {"type": "object", "properties": {"a": {"type": "string"}}, key: value}):
                    out, note = mcp.clean_schema(schema)
                    self.assertEqual(out, mcp.PERMISSIVE_SCHEMA)
                    self.assertIn(key, note)
        # nested use is fine
        nested = {"type": "object", "properties": {"a": {"anyOf": [{"type": "string"}, {"type": "null"}]}}}
        self.assertEqual(mcp.clean_schema(nested), (nested, ""))

    def test_malformed_properties_and_required_are_repaired(self):
        for properties in (["a"], "x", {"a": "string"}, {"a": None}, {"a": ["string"]}):
            out, note = mcp.clean_schema({"type": "object", "properties": properties})
            self.assertEqual(out, mcp.PERMISSIVE_SCHEMA, properties)
            self.assertIn("malformed properties", note)
        props = {"a": {"type": "string"}, "b": {"type": "number"}}
        out, note = mcp.clean_schema({"type": "object", "properties": props, "required": "a"})
        self.assertEqual((out, note), ({"type": "object", "properties": props}, ""))
        out, note = mcp.clean_schema({"properties": props, "required": ["a", 3, "zz", "a", None],
                                      "$id": "urn:x", "$schema": "s", "additionalProperties": False})
        self.assertEqual((out, note), ({"type": "object", "properties": props, "required": ["a"],
                                        "additionalProperties": False}, ""))
        out, _ = mcp.clean_schema({"type": "object", "required": ["ghost"]})
        self.assertEqual(out, {"type": "object", "properties": {}})

    def test_sanitize_tools_notes_a_refused_schema(self):
        tools, _ = mcp.sanitize_tools([{"name": "t", "inputSchema": {"anyOf": [{"type": "object"}]}}])
        self.assertEqual(tools[0]["input_schema"], mcp.PERMISSIVE_SCHEMA)
        self.assertIn("anyOf", tools[0]["note"])

    def test_missing_type_and_properties_are_filled_in(self):
        self.assertEqual(mcp.clean_schema({}), ({"type": "object", "properties": {}}, ""))
        out, note = mcp.clean_schema({"properties": {"a": {}}})
        self.assertEqual((out["type"], note), ("object", ""))

    def test_non_object_schemas_become_permissive(self):
        for bad in (None, "x", [], {"type": "string"}, {"type": ["object", "null"]}):
            out, note = mcp.clean_schema(bad)
            self.assertEqual(out, mcp.PERMISSIVE_SCHEMA)
            self.assertTrue(note)

    def test_schema_size_cap(self):
        big = {"type": "object", "properties": {"p%d" % i: {"type": "string", "description": "x" * 100}
                                                for i in range(200)}}
        self.assertGreater(len(json.dumps(big)), mcp.MAX_SCHEMA_BYTES)
        out, note = mcp.clean_schema(big)
        self.assertEqual(out, mcp.PERMISSIVE_SCHEMA)
        self.assertIn("16 KB", note)
        small = {"type": "object", "properties": {"p": {"type": "string", "description": "x" * 15000}}}
        self.assertEqual(mcp.clean_schema(small)[1], "")

    def test_sanitize_tools(self):
        raw = [tool("ok", "  fine  "), {"name": 5}, "junk", tool("ok", "duplicate"), tool(""), tool("n" * 129),
               {"name": "notext", "title": "Title only"}, {"name": "long", "description": "d" * 5000},
               {"name": "badschema", "description": "x", "inputSchema": {"type": "array"}}, tool("ctl\nchar")]
        tools, dropped = mcp.sanitize_tools(raw)
        self.assertEqual([t["name"] for t in tools], ["ok", "notext", "long", "badschema"])
        self.assertEqual(dropped, 0)
        self.assertEqual(tools[0]["description"], "fine")
        self.assertEqual(tools[1]["description"], "Title only")
        self.assertEqual(len(tools[2]["description"]), mcp.MAX_DESCRIPTION)
        self.assertEqual(tools[3]["input_schema"], mcp.PERMISSIVE_SCHEMA)
        self.assertIn("note", tools[3])
        self.assertNotIn("note", tools[0])
        self.assertEqual(mcp.sanitize_tools(None), ([], 0))

    def test_at_most_64_tools_per_server(self):
        tools, dropped = mcp.sanitize_tools([tool("t%03d" % i) for i in range(70)])
        self.assertEqual((len(tools), dropped), (mcp.MAX_TOOLS_PER_SERVER, 6))
        self.assertEqual(tools[-1]["name"], "t063")


class ToolsetTests(unittest.TestCase):
    def test_specs_descriptions_and_disabled_tools(self):
        built = mcp.build_toolset([server(1, "Wiki\nSearch", [tool("find", "Find pages.", {
            "type": "object", "properties": {"q": {"type": "string"}}}), "write", "drop"], disabled=["drop"])])
        self.assertEqual([s["function"]["name"] for s in built.specs], ["mcp__wiki_search__find", "mcp__wiki_search__write"])
        first = built.specs[0]["function"]
        self.assertEqual(first["description"], "[MCP: Wiki Search] Find pages.")
        self.assertEqual(first["parameters"]["properties"], {"q": {"type": "string"}})
        self.assertEqual(built.specs[0]["type"], "function")
        self.assertNotIn("mcp__wiki_search__drop", built.refs)
        # the function name of a switched-off tool is still known (the UI shows it)
        self.assertEqual(built.names[(1, "drop")], "mcp__wiki_search__drop")
        self.assertEqual(built.dropped, [])

    def test_at_most_128_tools_per_program(self):
        servers = [server(i, "s%d" % i, ["t%02d" % n for n in range(50)]) for i in (1, 2, 3)]
        built = mcp.build_toolset(servers)
        self.assertEqual(len(built.specs), mcp.MAX_TOOLS_PER_PROGRAM)
        self.assertEqual(len(built.dropped), 150 - 128)
        self.assertEqual(built.dropped[0], "s3: t28")
        self.assertEqual(len({s["function"]["name"] for s in built.specs}), 128)

    def test_empty(self):
        built = mcp.build_toolset([])
        self.assertEqual((built.specs, built.refs, built.dropped), ([], {}, []))


class ResultTests(unittest.TestCase):
    def test_text_blocks_are_joined(self):
        text, err = mcp.format_result({"content": [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}]})
        self.assertEqual((text, err), ("one\ntwo", False))

    def test_structured_content_only_without_text(self):
        both = {"content": [{"type": "text", "text": "3"}], "structuredContent": {"sum": 3}}
        self.assertEqual(mcp.format_result(both)[0], "3")
        only = {"content": [], "structuredContent": {"sum": 3, "ok": True}}
        self.assertEqual(mcp.format_result(only)[0], '{"sum":3,"ok":true}')
        self.assertEqual(mcp.format_result({"structuredContent": [1, 2]})[0], "[1,2]")

    def test_non_text_blocks_are_summarised(self):
        text, _ = mcp.format_result({"content": [
            {"type": "image", "data": "AAAA" * 1000, "mimeType": "image/png"},
            {"type": "audio", "data": "AAAA", "mimeType": "audio/wav"},
            {"type": "resource_link", "uri": "file:///a/b.txt", "name": "b"},
            {"type": "resource", "resource": {"uri": "file:///c.rs", "text": "fn main() {}"}},
            {"type": "resource", "resource": {"uri": "file:///d.bin", "blob": "AAAA"}},
            {"type": "hologram"}, "junk", {"type": "text", "text": 5}]})
        self.assertEqual(text, "[image omitted]\n[audio omitted]\n[resource: file:///a/b.txt]\n"
                               "[resource: file:///c.rs]\nfn main() {}\n[resource: file:///d.bin]\n[hologram omitted]")
        self.assertNotIn("AAAA", text)

    def test_is_error_and_malformed(self):
        self.assertEqual(mcp.format_result({"content": [{"type": "text", "text": "boom"}], "isError": True}),
                         ("boom", True))
        self.assertEqual(mcp.format_result({"content": [], "isError": "yes"}), ("", False))
        self.assertTrue(mcp.format_result(None)[1])
        self.assertTrue(mcp.format_result([1])[1])

    def test_clip_and_scrub(self):
        clipped = mcp.clip("H" * 30000 + "T" * 30000)
        self.assertLess(len(clipped), mcp.RESULT_CAP + 100)
        self.assertTrue(clipped.startswith("H") and clipped.endswith("T"))
        self.assertIn("characters cut", clipped)
        self.assertEqual(mcp.clip("short"), "short")
        secrets = mcp.secret_values({"headers": {"Authorization": "Bearer tok-12345678", "X": "ab"},
                                     "env": {"TOKEN": "env-secret-1"}})
        self.assertEqual(sorted(secrets), ["Bearer tok-12345678", "env-secret-1"])
        out = mcp.scrub("got Bearer tok-12345678 / tok-12345678 / env-secret-1 / ab", secrets)
        self.assertEqual(out, "got *** / *** / *** / ab")

    def test_fingerprint_follows_the_connection_only(self):
        base = {"transport": "http", "url": "https://a/mcp", "headers": {"A": "1"}, "enabled": True,
                "disabled_tools": [], "timeout_seconds": 60}
        same = dict(base, enabled=False, disabled_tools=["x"], timeout_seconds=5)
        self.assertEqual(mcp.fingerprint(base), mcp.fingerprint(same))
        for change in ({"url": "https://b/mcp"}, {"headers": {"A": "2"}}, {"verify_tls": False}, {"transport": "stdio"}):
            self.assertNotEqual(mcp.fingerprint(base), mcp.fingerprint(dict(base, **change)))
        self.assertNotEqual(mcp.fingerprint(base, "a"), mcp.fingerprint(base, "b"))
        self.assertEqual(mcp.origin_of("HTTPS://Ex.com/x"), ("https", "ex.com", 443))
        self.assertEqual(mcp.origin_of("http://ex.com:8080/"), ("http", "ex.com", 8080))


class SseParserTests(unittest.TestCase):
    def test_events_fields_and_line_endings(self):
        parser = mcp._SseParser(1000)
        out = parser.feed(b": comment\r\nid: 7\r\nretry: 250\r\ndata: \r\n\r\nevent: message\ndata: {\"a\":")
        self.assertEqual(out, [])                       # the priming event has no data to deliver
        self.assertEqual((parser.last_id, parser.retry_ms), ("7", 250))
        out = parser.feed(b"1}\n\ndata: x\rdata: y\r\rdata:tail")
        self.assertEqual(out, [b'{"a":1}', b"x\ny"])
        self.assertEqual(parser.feed(b"\n\n"), [b"tail"])

    def test_split_crlf_and_size_cap(self):
        parser = mcp._SseParser(1000)
        self.assertEqual(parser.feed(b"data: a\r"), [])
        self.assertEqual(parser.feed(b"\n\r"), [])
        self.assertEqual(parser.feed(b"\n"), [b"a"])
        with self.assertRaises(mcp.McpError):
            for _ in range(100):
                parser.feed(b"data: " + b"x" * 500 + b"\n")


if __name__ == "__main__":
    unittest.main()
