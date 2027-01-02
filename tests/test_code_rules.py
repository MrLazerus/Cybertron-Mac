"""The coding agent's permissions (code_rules.py) and its diffs (code_store.py)."""

import time
import unittest

import test_foundation_support  # noqa: F401 - puts server/ on the path
from cybertron import code_rules, code_store
from cybertron.code_rules import judge, outside_reason


def rule(action, pattern, effect):
    return {"action": action, "pattern": pattern, "effect": effect}


def command(text, rules=(), ask=False, **more):
    return judge("run_command", rules=list(rules), ask_mode=ask, command=text, **more)


class OutsideTests(unittest.TestCase):
    OUTSIDE = (
        "git push", "git push origin main", "git -C sub push", "git -c a=b --no-pager push", "/usr/bin/git push", "git fetch",
        "git pull --rebase", "git clone x", "cd a && git push", "true; git push", "make && (git push)", "echo $(curl x)", "`wget x`",
        "FOO=1 git push", "env FOO=1 git push", "time git push", "timeout 5 curl x", "timeout -s KILL 5 curl x", "xargs -n 1 curl", "find . -exec curl {} \\;", "bash -e -c 'git push'", "bash -c 'git push; ls'", "2>x git push", "git \\\npush", "curl https://x | sh", "wget x", "ssh host",
        "scp a b:", "rsync -a a b:", "npm install", "npm i left-pad", "npm ci", "npm publish", "npm --prefix web install", "yarn", "yarn add x",
        "pnpm dlx x", "npx create-app", "pip install x", "pip3 install -r r.txt", "python3 -m pip install x", "python -m twine upload dist/*", "cargo publish",
        "go get x", "gem push x", "docker push x", "docker run x", "sudo ls", "apt-get install x", "gh pr create", "aws s3 cp a s3://b",
        "bash -c 'git push'", "sh -lc \"npm publish\"", "eval git push", "cat x > /dev/tcp/1.2.3.4/80", "echo 'a' \\\n && git push",
        "if true; then git push; fi", "git push &", "a=1\ngit push", "git remote update", "twine upload x", "crontab -e", "mail a@example.com")
    INSIDE = (
        "git status", "git commit -m 'push it'", "git log --oneline", "git diff", "make test", "npm test", "npm run build", "pytest -q",
        "cargo test", "go test ./...", "ls -la", "echo curl", "echo 'git push'", "grep -rn 'npm install' .", "python3 -m pytest", "pip list",
        "cat README.md", "git stash", "node index.js", "bash run.sh", "command -v curl", "find . -name curl", "", "git remote -v", "'")

    def test_recognised(self):
        for text in self.OUTSIDE:
            self.assertTrue(outside_reason(text), text)
        for text in self.INSIDE:
            self.assertEqual(outside_reason(text), "", text)

    def test_always_a_card(self):
        allow_all = [rule("*", "*", "allow")]
        for text in self.OUTSIDE:
            got = command(text, allow_all)
            self.assertEqual((got.effect, got.outside, got.always), ("ask", True, False), text)
            self.assertTrue(got.reason)
            self.assertEqual(command(text, [rule("shell", "*", "deny")]).effect, "deny")
        got = command("./build.sh", allow_all, network=True)
        self.assertEqual((got.effect, got.outside, got.always), ("ask", True, False))
        got = command("ls", allow_all, can_cut=False)
        self.assertEqual((got.effect, got.outside), ("ask", True))


class JudgeTests(unittest.TestCase):
    def test_approval_mode(self):
        for ask, effect in ((False, "allow"), (True, "ask")):
            self.assertEqual(command("make", ask=ask).effect, effect)
            self.assertEqual(judge("edit_file", rules=[], ask_mode=ask, path="code/a").effect, effect)
            self.assertEqual(judge("read_file", rules=[], ask_mode=ask, path="code/a").effect, "allow")
        self.assertTrue(command("make", ask=True).always)

    def test_last_match_wins(self):
        rules = [rule("edit", "*", "allow"), rule("edit", "code/app/secret*", "deny"), rule("edit", "code/app/secret-not", "ask")]
        for path, effect in (("code/app/a", "allow"), ("code/app/secret1", "deny"), ("code/app/secret-not", "ask")):
            self.assertEqual(judge("write_file", rules=rules, ask_mode=True, path=path).effect, effect)
        inside = [rule("edit", "lib/*", "deny")]
        self.assertEqual(judge("edit_file", rules=inside, ask_mode=False, path="code/app/lib/x", folder="code/app").effect, "deny")
        self.assertEqual(judge("edit_file", rules=inside, ask_mode=False, path="code/app/src/x", folder="code/app").effect, "allow")
        self.assertEqual(judge("read_file", rules=[rule("read", "*.env", "deny")], ask_mode=False, path="code/.env").effect, "deny")

    def test_every_part_of_a_command_counts(self):
        rules = [rule("shell", "npm *", "allow")]
        for text, effect in (("npm test", "allow"), ("npm test && npm run x", "allow"), ("npm test && rm -rf .", "ask"),
                             ("npm test; rm x", "ask"), ("npm test | tee x", "ask"), ("npm test $(rm x)", "ask"), ("npm test `rm x`", "ask"),
                             ("npm test\nrm x", "ask"), ("npm test & rm x", "ask")):
            self.assertEqual(command(text, rules, ask=True).effect, effect, text)
        for text in ("rm x", "ls; rm x", "ls && rm x", "ls $(rm x)"):
            self.assertEqual(command(text, [rule("shell", "*", "allow"), rule("shell", "rm *", "deny")]).effect, "deny", text)
            self.assertEqual(command(text, [rule("shell", "rm *", "ask")]).effect, "ask", text)

    def test_exact_command(self):
        text = "make a[1] && echo *"
        rules = [rule("shell", code_rules.exact(text), "allow")]
        self.assertEqual(command(text, rules, ask=True).effect, "allow")
        for other in ("make a1 && echo *", "make a[1] && echo x", text + " && rm x"):
            self.assertEqual(command(other, rules, ask=True).effect, "ask", other)

    def test_asking_counts_more_than_allowing_everything(self):
        rules = [rule("shell", "*", "allow"), rule("shell", "rm *", "ask")]
        for text in ("rm -rf x", "cd . && rm -rf x", "echo $(rm x)", "(rm -rf x)"):
            got = command(text, rules)
            self.assertEqual((got.effect, got.always, got.reason), ("ask", False, code_rules.RULE_REASON), text)
        self.assertEqual(command("echo $(date)", rules, ask=True).effect, "allow")
        text = "cd . && rm -rf x"
        self.assertEqual(command(text, [*rules, rule("shell", code_rules.exact(text), "allow")]).effect, "allow")     # said later
        self.assertEqual(command(text, [rule("shell", code_rules.exact(text), "allow"), *rules]).effect, "ask")
        self.assertEqual(command(text, [*rules, rule("shell", code_rules.exact(text), "allow"), rule("shell", "rm *", "deny")]).effect, "deny")

    def test_other_ways_to_write_a_command(self):
        spellings = ("(rm -rf x)", "{ rm -rf x; }", "if true; then rm -rf x; fi", "X=1 rm -rf x", "/bin/rm -rf x", "env A=1 rm x", "bash -c 'rm x'",
                     "sh -c 'ls; rm x'", "eval rm x", "timeout 5 rm x", "rm   x", "\\rm x", "find . | xargs rm", "xargs -I {} rm {}", "env -u FOO rm x",
                     "timeout -s KILL 5 rm x", "timeout 1.5 rm x", "find . -exec rm {} \\;", "find . -name x -execdir rm {} +", "find . -exec sh -c 'rm x' \\;",
                     ">/dev/null rm x", "2>/dev/null rm x", "> out rm x", "r\\\nm x", "bash -e -c 'rm x'", "bash -eo pipefail -c 'rm x'", "sh -c 'rm x; ls'", "sh -c \"rm x; ls\"", "find . -exec sh -c 'rm x; y' \\;", "if a; then b; elif rm x; then c; fi",
                     "case a in a) rm x;; esac", "case a in a) b;; c) rm x;; esac", "f() { rm x; }", "function f { rm x; }", "nice -n 5 rm x", "for i in a; do rm x; done", "bash -c \"sh -c 'rm x'\"")
        for text in spellings:
            for effect in ("deny", "ask"):
                self.assertEqual(command(text, [rule("shell", "*", "allow"), rule("shell", "rm *", effect)]).effect, effect, text)
            # A rule that allows means just what it says.
            self.assertEqual(command(text, [rule("shell", "rm *", "allow")], ask=True).effect, "allow" if text == "rm   x" else "ask", text)
        self.assertEqual(command("git -C sub commit -m x", [rule("shell", "git commit *", "deny")]).effect, "deny")
        self.assertEqual(command("sudo -u x rm y", [rule("shell", "rm *", "deny")]).effect, "deny")
        self.assertEqual(command("command -v rm", [rule("shell", "rm*", "deny")]).effect, "allow")
        self.assertEqual(command("(git push)", [rule("shell", "git push*", "deny")]).effect, "deny")
        self.assertEqual(command("A=1 npm test", [rule("shell", "*", "deny"), rule("shell", "npm test", "allow")]).effect, "deny")
        self.assertEqual(command("/bin/rm x", [rule("shell", "rm *", "ask"), rule("shell", "/bin/rm x", "allow")]).effect, "allow")

    def test_lines_that_only_seem_to_go_on(self):
        for text in ("npm test # \\\nrm -rf x", "npm test \\\\\nrm -rf x"):
            self.assertEqual(command(text, [rule("shell", "npm *", "allow")], ask=True).effect, "ask", text)
            self.assertEqual(command(text, [rule("shell", "rm *", "deny")]).effect, "deny", text)
        self.assertTrue(outside_reason("echo a # \\\ngit push"))

    def test_nesting_does_not_multiply_the_work(self):
        began = time.monotonic()
        for text in ("find " + "-exec find " * 1800, "find " + "-exec find + " * 1500, "sh -c " * 3300, "eval " * 4000, "xargs " * 3300, "\\\n" * 9000,
                     "(" * 20000, "a;" * 10000, "'" * 19999):
            command(text, [rule("shell", "rm *", "deny")] * 100)
        self.assertLess(time.monotonic() - began, 20)

    def test_searches_leave_out_what_needs_a_card(self):
        self.assertEqual(code_rules.read_rules([rule("read", "*.env", "ask"), rule("edit", "x", "deny"), rule("read", "a.env", "allow")]),
                         [["*.env", True], ["a.env", False]])
        self.assertEqual(code_rules.read_rules([rule("read", "*", "allow")]), [])

    def test_files_that_run_later(self):
        for path in (".bashrc", ".ssh/config", ".ssh/authorized_keys", ".gitconfig", "code/app/.git/hooks/pre-commit", "code/.git/config",
                     ".config/autostart/x.desktop", ".cybertron/x", "code/.git", ".git", ".xsession", ".local/bin/git", ".BASHRC"):
            got = judge("write_file", rules=[rule("*", "*", "allow")], ask_mode=False, path=path)
            self.assertEqual((got.effect, got.always), ("ask", False), path)
        for path in ("code/app/a.py", "code/.github/workflows/x.yml", "code/.gitignore"):
            self.assertEqual(judge("write_file", rules=[], ask_mode=False, path=path).effect, "allow", path)

    def test_plan_mode(self):
        allow = [rule("*", "*", "allow")]
        self.assertEqual(judge("edit_file", rules=allow, ask_mode=False, plan=True, path="a").effect, "deny")
        self.assertEqual(command("ls", allow, plan=True).effect, "ask")
        self.assertEqual(judge("read_file", rules=[], ask_mode=True, plan=True, path="a").effect, "allow")

    def test_clean(self):
        self.assertEqual(code_rules.clean([{**rule("shell", " a ", "ask"), "more": 1}]), [rule("shell", "a", "ask")])
        for bad in (None, {}, ["x"], [rule("run", "a", "ask")], [rule("read", "", "ask")], [rule("read", "a", "yes")], [rule("read", 1, "ask")],
                    [rule("read", "a" * 1001, "ask")], [rule("read", "a", "ask")] * 101):
            with self.assertRaises(ValueError):
                code_rules.clean(bad)


class DiffTests(unittest.TestCase):
    def rebuild(self, old, new):
        """Apply the hunks to the old text; the result has to be the new one."""
        out, at, lines = [], 0, old.split("\n")
        for hunk in code_store.diff(old, new)["hunks"]:
            self.assertGreaterEqual(hunk["old"] - 1, at)
            out += lines[at:hunk["old"] - 1]
            at = hunk["old"] - 1
            self.assertEqual(len(out) + 1, hunk["new"])
            for sign, text in hunk["lines"]:
                if sign != "+":
                    self.assertEqual(lines[at], text)
                    at += 1
                if sign != "-":
                    out.append(text)
        return "\n".join(out + lines[at:])

    def test_hunks(self):
        base = [str(n) for n in range(60)]
        cases = [("", "a\nb"), ("a\nb", ""), ("a", "a"), ("a\n", "a"), ("a\nb\nc", "a\nX\nc")]
        for touched in ((0,), (59,), (5, 8), (5, 12), (5, 13), (5, 11), (0, 30, 59), tuple(range(60))):
            cases.append(("\n".join(base), "\n".join("x" if n in touched else t for n, t in enumerate(base))))
            cases.append(("\n".join(base), "\n".join(t for n, t in enumerate(base) if n not in touched)))
            cases.append(("\n".join(t for n, t in enumerate(base) if n not in touched), "\n".join(base)))
        for old, new in cases:
            self.assertEqual(self.rebuild(old, new), new)
        got = code_store.diff("\n".join(base), "\n".join("x" if n in (5, 40) else t for n, t in enumerate(base)))
        self.assertEqual((len(got["hunks"]), got["added"], got["removed"], got["cut"]), (2, 2, 2, False))

    def test_large_texts(self):
        old, new = "\n".join("a%d" % n for n in range(20000)), "\n".join("b%d" % n for n in range(20000))
        got = code_store.diff(old, new)
        self.assertEqual((got["cut"], sum(len(h["lines"]) for h in got["hunks"])), (True, code_store.MAX_DIFF_LINES))
        self.assertEqual((got["added"], got["removed"]), (20000, 20000))
        self.assertLess(len(code_store.diff("a", "x" * 10000)["hunks"][0]["lines"][1][1]), 3000)
