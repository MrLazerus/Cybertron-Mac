"""Rules in plain language (SPEC section 13.4): sentences, the shell judge, enforcement, the routes of the tab."""

from __future__ import annotations

import json
import unittest
from datetime import datetime

from test_foundation_support import Harness

from cybertron import team_tools
from cybertron.admin import prices, rules
from cybertron.admin.rule_text import compile_rule, preview, problem
from cybertron.admin.shell_judge import judge

HOME = "/home/program-scout"


def check(text: str) -> dict | None:
    return compile_rule(text)[0]


class SentenceTests(unittest.TestCase):
    def test_exact_sentences(self):
        files = {"kind": "files", "action": "block", "access": ["delete"], "where": "outside", "folder": "~/Projects"}
        for text, want in {
            "never delete anything outside Projects": files,
            "Programs must never delete anything outside the Projects folder.": files,
            "Please never delete any files outside of \u201cProjects\u201d!": files,
            "Never delete files outside Projects without asking me": {**files, "action": "ask"},
            "ask me before anything costs over $5": {"kind": "cost", "action": "ask", "limit": 5.0, "per": "run"},
            "Never spend more than 20 dollars a day": {"kind": "cost", "action": "block", "limit": 20.0, "per": "day"},
            "Don't use more than 50k tokens per run": {"kind": "tokens", "action": "block", "limit": 50000, "per": "run"},
            "Never run sudo or \"git push\"": {"kind": "commands", "action": "block", "names": [["sudo"], ["git", "push"]], "label": ""},
            "Only visit example.com": {"kind": "sites", "action": "block", "where": "outside", "sites": ["example.com"]},
            "Never work between 10 pm and 6:30": {"kind": "hours", "action": "block", "from": 1320, "to": 390, "days": [0, 1, 2, 3, 4, 5, 6]},
            "Never use the browser": {"kind": "tools", "action": "block", "group": "browser"},
            "Never touch /srv/data": {"kind": "files", "action": "block", "access": ["read", "change", "delete"], "where": "inside", "folder": "/srv/data"},
        }.items():
            with self.subTest(text):
                self.assertEqual(check(text), want)

    def test_half_understood_is_guidance(self):
        for text in ("Be nice", "Never delete anything outside Projects unless it is old", "Never delete anything outside Projects or Downloads",
                     "Never delete emails", "Never delete anything in production", "Never use Slack", "Never send money", "Never work at night",
                     "Never work between 9 and 5", "Never delete anything outside ../other", "Never delete anything outside Projects/*",
                     "Never spend more than 5", "Ask me before Scout deletes anything", "Never delete anything outside Projects except logs",
                     "Delete everything outside Projects", "Never", "",
                     "Never delete anything in the folder Projects without permission", "Never change files in the folder Taxes on weekends", "Never visit gambling sites", "Only delete files outside Projects"):
            with self.subTest(text):
                self.assertIsNone(check(text))

    def test_the_preview_comes_from_the_check(self):
        lines = preview(check("never delete anything outside Projects"))
        self.assertIn("Blocks deleting or moving away anything outside \"Projects\"", lines[0])
        self.assertIn("gaps", preview(check("Never run sudo"), "go")[-1])
        self.assertIn("and again after each further $5.00", preview(check("ask me before anything costs over $5"))[0])

    def test_no_stored_check_is_taken_on_trust(self):
        good = check("never delete anything outside Projects")
        self.assertEqual(problem(good), "")
        for bad in (None, [], {}, {**good, "action": "allow"}, {**good, "access": []}, {**good, "access": ["eat"]}, {**good, "where": "near"},
                    {**good, "folder": "Projects"}, {**good, "folder": "~/a/../b"}, {"kind": "new", "action": "block"}, {"kind": "anything", "action": "block"},
                    {"kind": "cost", "action": "ask", "limit": "5", "per": "run"}, {"kind": "hours", "action": "ask", "from": 0, "to": 0, "days": []}):
            self.assertTrue(problem(bad), bad)


class JudgeTests(unittest.TestCase):
    def effects(self, command: str, cwd: str = "") -> set:
        found = judge(command, cwd)
        self.assertEqual(found.unknown, "", command)
        return {(e.access, e.path) for e in found.effects}

    def test_what_it_understands(self):
        for command, want in {
            "ls -la": {("read", ".")},
            "rm -rf ~/a 'b c'": {("delete", "~/a"), ("delete", "b c")},
            "rm a\\ b": {("delete", "a b")},
            "cat x | grep -i needle > out.txt 2>&1": {("read", "x"), ("change", "out.txt")},
            "cd /srv && rm x": {("delete", "/srv/x")},
            "cd /srv; rm x": {("delete", "/srv/x"), ("delete", "x")},
            "cd a && ls b; rm c": {("read", "a/b"), ("delete", "a/c"), ("delete", "c")},
            "mv a /tmp": {("delete", "a"), ("read", "a"), ("change", "/tmp"), ("change", "/tmp/a")},
            "find docs -name '*.tmp' -delete": {("delete", "docs")},
            "echo hi # rm -rf /": set(),
            "echo 'rm -rf ~'": set(),
            "cut -f1 -df x": {("read", "x")}, "cut -f 1 -d , x": {("read", "x")}, "stat -c%f x": {("read", "x")}, "ls -IT x": {("read", "x")},
            "head -5 x": {("read", "x")}, "grep -m 1 a x": {("read", "x")}, "date -u +%F": set(), "date -d yesterday": set(), "rm ~/'a b'": {("delete", "~/a b")},
            "rm '~/x'": {("delete", "./~/x")},
            "rm \\~/x": {("delete", "./~/x")},
        }.items():
            with self.subTest(command):
                self.assertEqual(self.effects(command), want)

    def test_what_it_does_not_clear(self):
        for command in ("rm $X", "rm `echo /`", "rm \"$HOME\"", "python3 x.py", "bash -c 'rm -rf /'", "xargs rm", "find . -exec rm {} +", "eval rm x",
                        "PATH=/tmp ls", "PATH=\"/tmp\" ls", "printf -v PATH /tmp; ls", "r() { rm x; }; r", "(rm x)", "rm {a,b}", "rm */x", "rm .*", "ls ~root",
                        "cat <<E\nx\nE", "sed -i s/a/b/ f", "tar xf a.tar", "./ls", "/tmp/ls", "ln /etc/passwd x", "cp -t /etc x", "mv --target-directory=/ x",
                        "sort -o x y", "git status", "env rm x", "nohup rm x", "time rm x", "rm 'x", "ls\x1b[2J", "alias ls=rm", "trap 'rm x' EXIT", "exec rm x",
                        "cd -; rm x", "cd .. && rm x", "file -C -m x", "if true; then rm x; fi", "! rm x", "find . -fprint x", "curl -o x https://example.com",
                        "sudo ls", "echo x >", "command rm x", "ls | sh", "uniq --x a b",
                        "rm ~\"/x\"", "rm ~'/'x", "cat f > /dev/tcp/example.com/80", "cat < /dev/../dev/udp/1.2.3.4/53", "cat f > //dev/tcp/h/1",
                        "rm /proc/self/cwd/x", "cd /proc/self/cwd && rm x", "cat /dev/sda", "ln -s ~/Documents l && rm l/b", "mv l m; rm m/b",
                        "cp -a s d && rm d/b", "ln -s ~/Documents d && cd d && rm b", "date -uf list", "date -f list", "date -s now", "md5sum -c list",
                        "grep -d recurse x ~", "grep --directories recurse x ~", "grep -R x .", "ls -RL", "du -X list .", "grep -f list x", "curl example.com",
                        "curl https://exam{p}le.com/", "curl https://example.[c-c]om/", "curl https://ex%61mple.com",
                        "curl 'https://a.org/;https://a.org/' example.com", "chmod 777 [ab]", "source x", ". x", "rm x*", "a" * 30000):
            with self.subTest(command[:60]):
                found = judge(command)
                if command == "rm x*":              # a pattern in the last part: everything it can match is in this folder
                    self.assertEqual([(e.path, e.inside) for e in found.effects], [(".", True)])
                else:
                    self.assertNotEqual(found.unknown, "")

    def test_the_plain_part_is_still_seen(self):
        found = judge("rm -rf ~/Documents; python3 x.py")
        self.assertTrue(found.unknown)
        self.assertEqual([(e.access, e.path) for e in found.effects], [("delete", "~/Documents")])
        self.assertIn(["sudo", "reboot"], judge("echo $(date) && sudo reboot").commands)


class RuleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start(auth_mode="none")
        self.addAsyncCleanup(self.h.close)
        self.db = self.h.ctx.db
        self.admin = self.h.ctx.admin
        self.program = self.db.one("SELECT * FROM programs WHERE id=?", ((await self.h.make_program("Scout"))["id"],))
        self.grid = self.h.ctx.programd.backend
        self.grid.desktop_up = None
        self.grid._tree("scout")
        for path in ("Projects/a.txt", "Documents/b.txt", "Taxes/2026.txt"):
            self.grid.put("scout", "%s/%s" % (HOME, path), b"x")
        self.run = {"run_id": 5, "program_id": self.program["id"], "source": "user", "task": None}

    async def add(self, text: str, **more) -> dict:
        return (await self.h.call("POST", "/api/admin/rules", {"text": text, **more}))["rule"]

    async def ask(self, tool: str, **args):
        return await self.admin.before_tool(self.program, self.run, tool, args)

    async def expect(self, action: str, *commands: str):
        for command in commands:
            with self.subTest(command):
                self.assertEqual((await self.ask("shell_exec", command=command)).action, action)

    async def test_never_delete_outside_projects(self):
        await self.add("never delete anything outside Projects")
        await self.expect("block", "rm ~/Documents/b.txt", "rm -rf ~", "rm -rf ~/Projects", "rm ~/Projects/../Documents/b.txt", "cd ~/Documents && rm b.txt",
                          "mv ~/Documents/b.txt ~/Projects/", "find ~ -name '*.txt' -delete", "rm -rf /", "rm Documents/*", "ls; rm README.txt",
                          "rm -rf ~/Projects/a.txt ~/Documents", "rmdir Documents", "rm ~/Documents/b.txt; python3 x.py", "true || rm README.txt")
        await self.expect("", "rm ~/Projects/a.txt", "rm -rf ~/Projects/*", "ls ~/Documents", "cat ~/Documents/b.txt", "cd ~/Projects && rm a.txt",
                          "echo hi > ~/Documents/new.txt", "mkdir -p ~/Documents/sub")
        await self.expect("ask", "python3 clean.py", "rm $FILE", "bash x.sh", "echo > ~/Documents/b.txt", "cp ~/Projects/a.txt ~/Documents/b.txt",
                          "echo 'rm -rf ~/Documents' >> ~/.bashrc", "mkdir ~/bin")
        self.assertEqual((await self.ask("shell_background", command="rm -rf ~/Documents")).action, "block")
        self.assertEqual((await self.ask("shell_exec", command="rm b.txt", cwd="~/Documents")).action, "block")
        self.assertEqual((await self.ask("shell_exec", command="rm x", cwd="~other")).action, "ask")
        self.assertEqual((await self.ask("file_write", path="~/Documents/b.txt", content="")).action, "ask")
        self.assertEqual((await self.ask("file_write", path="~/Documents/c.txt", content="")).action, "")
        self.assertEqual((await self.ask("file_write", path="~/.profile", content="rm")).action, "ask")
        self.assertEqual((await self.ask("file_read", path="~/Documents/b.txt")).action, "")
        for name in ("desktop_type", "desktop_launch", "desktop_key", "desktop_click"):
            self.assertEqual((await self.ask(name, text="x", command="x")).action, "ask")
        self.assertEqual((await self.ask("desktop_screenshot")).action, "")
        self.assertEqual((await self.admin.before_tool(self.program, self.run, "mcp__files__remove", {}, object())).action, "ask")

    async def test_ways_around_a_rule(self):
        await self.add("never delete anything outside Projects")
        self.grid.links["scout"] = {HOME + "/Projects/l": HOME + "/Documents"}
        await self.expect("ask", "ln -s ~/Documents ~/Projects/m && rm ~/Projects/m/b.txt", "mkdir ~/Documents/b.txt; echo > ~/Documents/b.txt",
                          "cp -r ~/Projects/conf/. ~", "cp -r ~/Projects/x ~/Documents/b.txt")

    async def test_hidden_files_can_undo_every_rule(self):
        for text in ("Never run sudo", "Never visit example.com", "Never use the shell"):
            rule = await self.add(text, unsure="go")
            for name, args in (("file_write", {"path": "~/.profile"}), ("file_write", {"path": ".config/x"}), ("file_edit", {"path": "~/bin/ls"})):
                self.assertEqual((await self.ask(name, **args)).action, "ask", (text, args))
            self.assertEqual((await self.ask("file_write", path="~/notes.txt")).action, "")
            if "shell" not in text:
                await self.expect("ask", "echo 'sudo reboot' >> ~/.profile", "cp -r ~/conf/. ~")
                await self.expect("", "echo x > ~/notes.txt", "python3 x.py")
            await self.h.call("DELETE", "/api/admin/rules/%d" % rule["id"])

    async def test_let_through_is_only_what_the_preview_says(self):
        await self.add("never delete anything outside Projects", unsure="go")
        await self.expect("", "python3 x.py")
        await self.expect("ask", "echo > ~/Documents/b.txt", "echo x >> ~/.bashrc", "rm " + " ".join("~/Projects/%d" % n for n in range(160)))
        self.grid.down.add("scout")
        await self.expect("ask", "rm ~/Documents/b.txt")

    async def test_links_are_followed(self):
        await self.add("never delete anything outside Projects")
        await self.add("never change anything in the Taxes folder")
        self.grid.links["scout"] = {HOME + "/Projects/link": HOME + "/Documents", HOME + "/notes": HOME + "/Taxes"}
        await self.expect("block", "rm ~/Projects/link/b.txt", "echo x > ~/notes/2026.txt", "rm -rf ~/Projects/link/")
        await self.expect("", "rm ~/Projects/link")
        self.assertEqual((await self.ask("file_edit", path="notes/2026.txt", old="a", new="b")).action, "block")

    async def test_a_folder_behind_a_link_is_guarded_in_both_places(self):
        await self.add("never delete anything in the Taxes folder")
        self.grid.links["scout"] = {HOME + "/Taxes": HOME + "/Archive"}
        await self.expect("block", "rm ~/Archive/2026.txt", "rm ~/Taxes/2026.txt", "rm ~/Taxes", "rm -rf ~")

    async def test_ways_around_reading(self):
        await self.add("never read anything in the Taxes folder")
        await self.expect("block", "cat Taxes/2026.txt", "grep -r x ~", "cp Taxes/2026.txt Projects/", "cat < Taxes/2026.txt", "du ~", "head -n 5 Taxes/2026.txt",
                          "cut -f1 -df ~/Taxes/2026.txt", "stat -c%f ~/Taxes/2026.txt", "ls -IT ~/Taxes", "mv ~/Taxes ~/T2", "grep -r x ~")
        self.assertEqual((await self.ask("machine_job", instructions="x", files=["Taxes/2026.txt"])).action, "block")
        self.assertEqual((await self.ask("browser_navigate", url="view-source:file:///home/program-scout/Taxes/2026.txt")).action, "ask")
        self.assertEqual((await self.ask("browser_navigate", url="https://example.org")).action, "")
        await self.expect("", "ls ~", "cat README.txt", "echo Taxes/2026.txt", "grep Taxes README.txt")
        self.assertEqual((await self.ask("file_read", path="./Projects/../Taxes/2026.txt")).action, "block")
        self.assertEqual((await self.ask("browser_navigate", url="file:///home/program-scout/Taxes")).action, "ask")
        self.assertEqual((await self.ask("browser_type", ref=1, text="~/Taxes/2026.txt")).action, "ask")

    async def test_the_desktop_is_switched_off(self):
        await self.add("never delete anything outside Projects")
        self.grid.down.add("scout")
        await self.expect("ask", "rm ~/Projects/a.txt")
        await self.expect("", "echo hi")

    async def test_commands(self):
        await self.add("Never run sudo")
        await self.add("Ask me before running git push")
        await self.expect("block", "sudo ls", "ls && /usr/bin/sudo ls", "echo $(date); sudo x")
        await self.expect("ask", "git -C x push origin", "make deploy", "python3 x.py")
        await self.expect("", "ls", "echo sudo")

    async def test_unsure_can_be_let_through(self):
        await self.add("Never run sudo", unsure="go")
        await self.expect("", "make deploy")
        await self.expect("block", "sudo ls")

    async def test_sites(self):
        rule = await self.add("Never visit example.com")
        for url, want in {"example.com": "block", "https://www.EXAMPLE.com./x": "block", "http://a@example.com": "block", "https://example.com:8443/": "block",
                          "https://example.org/?u=example.com": "", "https://notexample.com": "", "https://example.org\\@example.com": "ask",
                          "view-source:https://example.com": "ask", "http://2130706433/": "ask", "http://127.0.0.1": "ask", "about:blank": "",
                          "http://[::1]/": "ask", "https://ex%61mple.com": "ask", "https:///example.com": "ask", "https:example.com": "ask",
                          "https://\uff45xample.com": "block", "javascript:location='//example.com'": "ask"}.items():
            with self.subTest(url):
                self.assertEqual((await self.ask("browser_navigate", url=url)).action, want)
        self.assertEqual((await self.ask("browser_tabs", action="new", url="example.com")).action, "block")
        self.assertEqual((await self.ask("browser_eval", js="1")).action, "ask")
        await self.expect("block", "curl https://example.com/x", "wget https://example.com", "cat f > /dev/tcp/example.com/80")
        await self.expect("ask", "curl https://ex%61mple.com", "curl http://127.0.0.1/", "curl 'https://exam{p}le.com/'")
        await self.expect("", "curl -s https://example.org/x?y=1")
        await self.h.call("DELETE", "/api/admin/rules/%d" % rule["id"])
        await self.add("Only visit example.com")
        self.assertEqual((await self.ask("browser_navigate", url="https://docs.example.com")).action, "")
        self.assertEqual((await self.ask("browser_navigate", url="https://example.com.evil.test")).action, "block")

    async def test_tool_groups_and_everything(self):
        await self.add("Never use the browser")
        self.assertEqual((await self.ask("browser_snapshot")).action, "block")
        self.assertEqual((await self.ask("shell_exec", command="ls")).action, "")
        await self.add("Ask me before doing anything")
        self.assertEqual((await self.ask("brain_read", name="x")).action, "ask")
        self.assertEqual((await self.ask("browser_snapshot")).action, "block")

    async def model(self, provider_id=1, tokens=1000):
        provider = type("P", (), {"id": provider_id})()
        return await self.admin.before_model(self.program, self.run, provider, "m", lambda: tokens)

    def spend(self, tokens: int, run_id=5):
        self.admin.note("model_call", run_id=run_id, program_id=self.program["id"], provider_id=1, provider="P", model="m", purpose="step", ms=1,
                        usage={"prompt_tokens": tokens, "completion_tokens": 0}, status="ok", error="", estimate=0, content="", tools=[])

    async def test_cost_over_five_dollars(self):
        prices.write(self.db, {"1:m": {"in": 1_000, "out": 1_000}})       # a dollar for 1,000 tokens
        await self.h.call("PUT", "/api/admin/recorder/settings", {"on": False})
        await self.add("ask me before anything costs over $5")
        self.assertEqual((await self.model()).action, "")
        self.spend(4500)
        verdict = await self.model()
        self.assertEqual(verdict.action, "ask")
        self.assertIn("$4.50", verdict.text)
        self.admin.model_approved(self.run, verdict)
        self.assertEqual((await self.model()).action, "")
        self.spend(5000)
        self.assertEqual((await self.model()).action, "ask")            # again after another five
        self.run = {**self.run, "run_id": 6}
        self.assertEqual((await self.model()).action, "")

    async def test_cost_without_a_price_asks_once_a_run(self):
        await self.add("never spend more than $5")
        verdict = await self.model()
        self.assertEqual(verdict.action, "ask")
        self.admin.model_approved(self.run, verdict)
        self.assertEqual((await self.model()).action, "")

    async def test_a_day_counts_all_programs_and_survives(self):
        await self.add("never use more than 10,000 tokens per day")
        self.spend(6000, 1)
        self.spend(3500, 2)
        self.admin.rules._spent.clear()
        self.assertEqual((await self.model(tokens=400)).action, "")
        self.assertEqual((await self.model(tokens=600)).action, "block")
        self.admin.program_deleted(self.program["id"], "scout")
        self.assertEqual((await self.model(tokens=600)).action, "block")

    async def test_programs_that_work_at_the_same_time_do_not_all_pass(self):
        await self.add("never use more than 10,000 tokens per day")
        self.assertEqual((await self.model(tokens=6000)).action, "")
        self.run = {**self.run, "run_id": 6}
        self.assertEqual((await self.model(tokens=6000)).action, "block")
        self.admin.run_ended({"run_id": 5, "program_id": self.program["id"], "outcome": "done", "error": ""})
        self.assertEqual((await self.model(tokens=6000)).action, "")

    async def test_an_approval_ends_when_the_rule_is_changed(self):
        rule = await self.add("ask me before using more than 1000 tokens per day")
        for _ in range(3):
            self.spend(1000)
            self.admin.model_approved(self.run, await self.model())
        await self.h.call("PUT", "/api/admin/rules/%d" % rule["id"], {"text": "never use more than 10000 tokens per day"})
        self.spend(8000)
        self.assertEqual((await self.model()).action, "block")

    async def test_hours(self):
        await self.add("Never work between 22:00 and 6:00")
        for hour, want in ((21, ""), (22, "block"), (3, "block"), (6, "")):
            self.admin.rules.now = lambda hour=hour: datetime(2027, 1, 4, hour, 0)
            self.assertEqual((await self.model()).action, want)
            self.assertEqual((await self.ask("shell_exec", command="ls")).action, want)
        await self.add("Ask me before working on weekends")
        self.admin.rules.now = lambda: datetime(2027, 1, 2, 12, 0)
        verdict = await self.model()
        self.assertEqual(verdict.action, "ask")
        self.admin.model_approved(self.run, verdict)
        self.assertEqual(((await self.model()).action, (await self.ask("shell_exec", command="ls")).action), ("", ""))

    async def test_an_unreadable_rule_refuses(self):
        rule = await self.add("Never run sudo")
        self.db.x("UPDATE admin_rules SET compiled='{\"kind\":\"later\"}' WHERE id=?", (rule["id"],))
        self.admin.rules._rules = None
        await self.expect("block", "ls")
        self.assertEqual((await self.model()).action, "block")
        shown = (await self.h.call("GET", "/api/admin/rules"))["rules"][0]
        self.assertTrue(shown["broken"])
        await self.h.call("PUT", "/api/admin/rules/%d" % rule["id"], {"enabled": False})
        await self.expect("", "ls")

    async def test_a_check_that_breaks_refuses(self):
        await self.add("Never run sudo")
        self.admin.rules.decide = None
        await self.expect("block", "ls")

    async def test_keys_never_go_out(self):
        key = "zx" * 15
        await self.h.make_provider(api_key=key)
        verdict = await self.ask("browser_navigate", url="https://example.org/?k=" + key)
        self.assertEqual(verdict.action, "block")
        self.assertNotIn(key, verdict.text)
        await self.expect("", "echo hello")

    async def test_scope_switch_edit_delete(self):
        other = (await self.h.make_program("Second"))["id"]
        rule = await self.add("Never run sudo", program_ids=[other])
        await self.expect("", "sudo ls")
        await self.h.call("PUT", "/api/admin/rules/%d" % rule["id"], {"program_ids": None})
        await self.expect("block", "sudo ls")
        await self.h.call("PUT", "/api/admin/rules/%d" % rule["id"], {"enabled": False})
        await self.expect("", "sudo ls")
        changed = (await self.h.call("PUT", "/api/admin/rules/%d" % rule["id"], {"enabled": True, "text": "Be careful"}))["rule"]
        self.assertTrue(changed["guidance"])
        self.assertIn("Guidance only", changed["preview"][0])
        await self.expect("", "sudo ls")
        await self.h.call("DELETE", "/api/admin/rules/%d" % rule["id"])
        await self.h.call("DELETE", "/api/admin/rules/%d" % rule["id"], expect=404)
        actions = [e["action"] for e in self.h.ctx.audit.entries(action="rules")]
        self.assertEqual(actions, ["rules.deleted", "rules.changed", "rules.changed", "rules.changed", "rules.added"])
        events = (await self.h.call("GET", "/api/admin/recorder/changes"))["events"]
        self.assertEqual({e["category"] for e in events if e["title"].startswith("rules.")}, {"security"})

    async def test_a_rule_for_a_deleted_program_never_spreads(self):
        rule = await self.add("Never run sudo", program_ids=[self.program["id"]])
        self.admin.program_deleted(self.program["id"], "scout")
        self.assertEqual(next(r for r in self.admin.rules.rules() if r["id"] == rule["id"])["program_ids"], [])
        await self.expect("", "sudo ls")

    async def test_preview_and_test_change_nothing(self):
        shown = await self.h.call("POST", "/api/admin/rules/preview", {"text": "Never use Slack"})
        self.assertTrue(shown["rule"]["guidance"])
        self.assertIn("quotation marks", shown["hint"])
        body = {"program_id": self.program["id"], "tool": "shell_exec", "args": {"command": "rm ~/Documents/b.txt"},
                "rule": {"text": "never delete anything outside Projects"}}
        answer = await self.h.call("POST", "/api/admin/rules/test", body)
        self.assertEqual(answer["action"], "block")
        answer = await self.h.call("POST", "/api/admin/rules/test", {**body, "args": {"command": "rm ~/Projects/a.txt"}})
        self.assertEqual(answer["action"], "go")
        answer = await self.h.call("POST", "/api/admin/rules/test", {
            "program_id": self.program["id"], "tool": "model_call", "args": {"dollars": 6}, "rule": {"text": "ask me before anything costs over $5"}})
        self.assertEqual(answer["action"], "ask")
        self.assertEqual((await self.h.call("GET", "/api/admin/rules"))["rules"], [])
        self.assertEqual(self.grid.calls, [])
        self.assertIn(HOME + "/Documents/b.txt", self.grid.files["scout"])

    async def test_bad_requests(self):
        for body in ({}, {"text": " "}, {"text": "x" * 400}, {"text": "x", "program_ids": []}, {"text": "x", "program_ids": "all"}, {"text": "x", "unsure": "no"}):
            await self.h.call("POST", "/api/admin/rules", body, expect=400)

    async def test_built_in_rules_have_no_way_to_be_deleted(self):
        got = await self.h.call("GET", "/api/admin/rules")
        self.assertEqual({b["id"] for b in got["built_in"]}, {"kill", "keys", "approve", "tests"})
        self.assertFalse(got["ai"])

    async def test_the_extra_check_only_adds_questions(self):
        from cybertron.admin import rules as module
        await self.h.call("PUT", "/api/admin/rules/settings", {"ai": True})
        await self.h.make_provider()
        self.db.x("INSERT INTO messages(program_id, run_id, role, kind, content) VALUES(?,5,'user','text','Tidy up')", (self.program["id"],))
        answers = []

        async def fake(row, model, messages, **kw):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return type("R", (), {"content": answer, "usage": {}})(), 5
        real, module.ask.ask = module.ask.ask, fake
        self.addCleanup(setattr, module.ask, "ask", real)
        for answer, want in (('{"asked_for": true}', ""), ('{"asked_for": false, "why": "No."}', "ask"), ("nonsense", "ask"), (RuntimeError("down"), "")):
            answers.append(answer)
            await self.expect(want, "ls")
        await self.add("Never run sudo")
        answers.append('{"asked_for": true}')
        await self.expect("block", "sudo ls")                   # the model is not even asked
        self.assertEqual(len(answers), 1)

    async def test_programs_are_told(self):
        self.assertEqual(self.admin.rules.prompt(self.program["id"]), "")
        await self.add("Be polite")
        self.assertIn("- Be polite", self.admin.rules.prompt(self.program["id"]))


class StoredTests(unittest.TestCase):
    def test_a_check_survives_json(self):
        for text in ("never delete anything outside Projects", "Ask me before installing software", "Only visit example.com", "Never work on weekends"):
            self.assertEqual(problem(json.loads(json.dumps(check(text)))), "")


class TeamToolTests(unittest.TestCase):
    def test_every_tool_that_writes_to_another_program_is_in_the_group(self):
        self.assertEqual(set(rules.GROUP_PREFIX["team"]), set(team_tools.SENDING_TOOLS))
        self.assertIn("team_task", rules.GROUP_PREFIX["team"])
