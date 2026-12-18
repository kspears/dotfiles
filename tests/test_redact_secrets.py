"""Behavior tests for dot_claude/hooks/executable_redact-secrets.py.

Secret-shaped values below are assembled at runtime from harmless pieces so this
file never contains a string a secret scanner, or the hook itself, would flag.
"""
import json
import os
import tempfile
import time
import unittest

from hookrun import run_hook

HOOK = "redact-secrets.py"
REDACTED = "[REDACTED]"

ANTHROPIC = "sk-" + "ant-" + "a" * 40
OPENAI = "sk-" + "proj-" + "b" * 40
GITHUB_PAT = "ghp" + "_" + "c" * 36
GITHUB_OAUTH = "gho" + "_" + "d" * 36
AWS_KEY = "AKIA" + "E" * 16
PEM = (
    "-----BEGIN OPENSSH " + "PRIVATE KEY-----\n"
    "ZmFrZS1rZXktbWF0ZXJpYWw=\n"
    "-----END OPENSSH " + "PRIVATE KEY-----"
)
PGP = (
    "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----\n\n"
    "bGlrZS1hLXBncC1rZXk=\n"
    "-----END PGP " + "PRIVATE KEY BLOCK-----"
)


def post(response, tool="Bash"):
    return {"hook_event_name": "PostToolUse", "tool_name": tool, "tool_response": response}


def bash_response(stdout, stderr=""):
    """The shape of a Bash tool_response, which a replacement must keep."""
    return {"stdout": stdout, "stderr": stderr, "interrupted": False, "isImage": False}


class RedactSecretsTest(unittest.TestCase):
    def replacement(self, response, tool="Bash"):
        """The updatedToolOutput the hook returns, checked against the strict
        envelope: the harness ignores one it does not recognise."""
        res = run_hook(HOOK, post(response, tool))
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.output
        self.assertIsNotNone(out, "expected a replacement, hook printed nothing")
        self.assertEqual(set(out), {"hookSpecificOutput"})
        spec = out["hookSpecificOutput"]
        self.assertEqual(set(spec), {"hookEventName", "updatedToolOutput"})
        self.assertEqual(spec["hookEventName"], "PostToolUse")
        return spec["updatedToolOutput"]

    def assertRedacted(self, response, secret, keeps=(), tool="Bash"):
        new = self.replacement(response, tool)
        text = json.dumps(new)
        self.assertNotIn(secret, text)
        self.assertIn(REDACTED, text)
        for kept in keeps:
            self.assertIn(kept, text)
        return new

    def test_secret_shapes_are_redacted(self):
        cases = [
            ("anthropic", ANTHROPIC),
            ("openai", OPENAI),
            ("github pat", GITHUB_PAT),
            ("github oauth", GITHUB_OAUTH),
            ("aws access key", AWS_KEY),
            ("pem private key", PEM),
            ("pgp private key block", PGP),
        ]
        for label, secret in cases:
            with self.subTest(label):
                self.assertRedacted(
                    {"stdout": f"before {secret} after", "stderr": ""}, secret,
                    keeps=("before", "after"),
                )

    def test_env_assignments_keep_the_name_and_drop_the_value(self):
        # Each line is "<prefix><value><suffix>"; the value is split off so this
        # file's own text is not a NAME=value match.
        for prefix, value, suffix in (
            ("GITHUB_TOKEN=", "abc123xyz", ""),
            ("export DB_PASSWORD = ", "hunter2", ""),
            ("aws_secret=", "s3cr3t", ""),
            ("API_KEY=", "k3y", ",other"),
            ("aws_secret_access_key = ", "wJalrFAKEFAKE", ""),
            ("MY_SECRET\t=\t", "tabbed", ""),
            ("export PGPASSWORD=", "pgfake", ""),
            ("PGPASSWORD=", "pgfake", " psql -h db"),
            ("APP_SECRET=", "$ecret-but-literal", ""),
            # Literals that look a little like references or code.
            ("DB_PASSWORD=", "$k9fakeval", ""),
            ("DB_PASSWORD=", "Xk9(Zq9fake", ""),
            ("DB_PASSWORD=", "ab[Zq9fake", ""),
            ("API_KEY=", "<x>Zq9fake", ""),
        ):
            line = prefix + value + suffix
            name = prefix.split("=")[0].split()[-1]
            with self.subTest(line=line):
                new = self.assertRedacted(bash_response(line), value, keeps=(name,))
                self.assertEqual(new["stdout"], prefix + REDACTED + suffix)

    def test_quoted_env_values_are_redacted(self):
        # The .env shape: a bare `=`, a quoted value, and the line ending after it.
        value = "fake" + "-value-12345"
        for before, after in (
            ('API_TOKEN="', '"'),
            ("export DB_PASSWORD='", "'"),
            ('STRIPE_SECRET="', '"  # live key'),
            ('PGPASSWORD="', '"'),
            ('app/.env.example:3:API_KEY="', '"'),  # grep -n
            ('     3\tAPI_KEY="', '"'),            # cat -n, as Read prints
            ('docker run -e API_KEY="', '"'),
            ('API_KEY="', '"\r'),                  # CRLF line ending
            ('+API_TOKEN="', '"'),                   # a diff
            ('-API_TOKEN="', '"'),
            ('config.sh-12-API_TOKEN="', '"'),       # grep context
            ('export API_' + 'TOKEN="', '";'),
        ):
            with self.subTest(before=before):
                new = self.assertRedacted(bash_response(before + value + after), value)
                self.assertEqual(new["stdout"], before + REDACTED + after)
        # Literals that start with $ but are not a shell expansion.
        for literal in ("$" + value + "!", "$k9" + value, "${k9Q2xZfake", "$7k9Q2xZfake"):
            with self.subTest(literal=literal):
                secret = value if value in literal else literal.lstrip("${")
                new = self.assertRedacted(bash_response("DB_" + f'PASSWORD="{literal}"'), secret)
                self.assertEqual(new["stdout"], "DB_" + 'PASSWORD="' + REDACTED + '"')

    def test_quoted_values_in_code_pass_through(self):
        for text in (
            'SORT_KEY = "name"',
            'items.sort(sort_key="name")',
            '    cache_key="user-profile-cache",',
            'API_KEY="abc" if debug else None',
            'GITHUB_TOKEN="$(gh auth token)"',
            'API_KEY="${API_KEY}"',
            'API_KEY="<your-key-here>"',
            'API_KEY=""',
            'local sort_key="$1"',
            'SSH_KEY="$HOME/.ssh/id_ed25519"',
            'DB_PASSWORD="${DB_PASSWORD:-changeme}"',
            'API_KEY="$API_KEY"',
            'SSH_KEY="$1/id_rsa"',
        ):
            with self.subTest(text=text):
                res = run_hook(HOOK, post(bash_response(text)))
                self.assertTrue(res.allowed, res.stdout)

    def test_read_and_grep_redact_only_secret_shapes(self):
        # Code keeps its NAME=value lines, so Claude sees and can edit it as it is.
        code = ("id = Column(Integer, primary_" + "key=True)\n"
                "client = OpenAI(api_" + "key=api_key)\n"
                'export API_' + 'TOKEN="' + "fake" + '-value-12345"\n')
        read = {"type": "text", "file": {
            "filePath": "/repo/app/models.py", "content": code + f"aws = '{AWS_KEY}'\n",
            "numLines": 4, "startLine": 1, "totalLines": 4}}
        new = self.assertRedacted(read, AWS_KEY, tool="Read")
        self.assertEqual(new["file"]["content"], code + f"aws = '{REDACTED}'\n")
        self.assertEqual(new["file"]["numLines"], 4)
        grep = {"mode": "content", "numFiles": 1, "filenames": [],
                "content": f"app/ci.sh:1:TOKEN={GITHUB_PAT}", "numLines": 1}
        new = self.assertRedacted(grep, GITHUB_PAT, tool="Grep")
        self.assertEqual(set(new), set(grep))
        for tool in ("Read", "Grep"):
            with self.subTest(tool=tool):
                res = run_hook(HOOK, post({"type": "text", "file": {"content": code}}, tool))
                self.assertTrue(res.allowed, res.stdout)

    def test_grep_lines_from_env_files_lose_every_value(self):
        value = "fake" + "-value-12345"
        code = ["app/main.py:5:    cache_" + "key=user_id",
                'app/s.py-10-load_dotenv("/app/.env.local")']
        env = ["app/.env.ci:3:STRIPE_SECRET_" + "KEY=" + value,
               "app/.env.bak-4-DB_" + "PASSWORD=" + value,
               "/app/.env.bak:PASSWORD=" + value,
               "app/.env.ci:7:export SENTRY_DSN=https://" + value + "@o1.example.io/1"]
        templates = [".env.example:1:API_" + "KEY=REPLACE_ME",
                     "p/.env.example-2-API_" + "KEY=REPLACE_ME"]
        content = "\n".join(env[:1] + code + env[1:] + templates + [""])
        grep = {"mode": "content", "numFiles": 4, "filenames": [], "content": content}
        new = self.assertRedacted(grep, value, tool="Grep")
        lines = new["content"].split("\n")
        self.assertEqual(lines[1:3], code)
        self.assertEqual(lines[6:8], templates)
        for line in lines[:1] + lines[3:6]:
            self.assertTrue(line.endswith("=" + REDACTED), line)
        self.assertTrue(lines[0].startswith("app/.env.ci:3:STRIPE_SECRET_"), lines[0])

    def test_url_passwords_keep_the_rest_of_the_url(self):
        for url, password in (
            ("postgres://app:" + "pgfake" + "@db.internal:5432/app", "pgfake"),
            ("DATABASE_URL=mysql://root:" + "s3cr3t" + "@localhost/db", "s3cr3t"),
            ("https://x-access-token:" + "tokfake" + "@github.com/o/r.git", "tokfake"),
            ("postgres://u:" + "ab@cdfake" + "@db/app", "ab@cdfake"),
        ):
            with self.subTest(url=url):
                new = self.assertRedacted(bash_response(url), password)
                self.assertEqual(new["stdout"], url.replace(password, REDACTED))

    def test_a_key_stored_as_a_value_is_replaced_whole(self):
        for sep in ("\n", "\\n"):  # real line breaks, and .env's literal \n
            with self.subTest(sep=sep):
                line = "JWT_PRIVATE_KEY=" + PEM.replace("\n", sep)
                new = self.assertRedacted(bash_response(line), "ZmFrZS1rZXktbWF0ZXJpYWw=")
                self.assertEqual(new["stdout"], "JWT_PRIVATE_KEY=" + REDACTED)

    def test_long_runs_finish_quickly(self):
        # Each pattern must stay linear: a hook that times out lets the output through.
        for label, text in (("dotted", "a." * 200000), ("kebab", "ab-" * 150000),
                            ("schemes", "a://b:" * 80000), ("names", "A_KEY " * 80000),
                            ("equals", "=" * 400000),
                            ("quoted", 'A_KEY="x ' * 60000),
                            ("lines", 'A_KEY="x"y\n' * 60000),
                            ("comments", (" A_" + 'KEY="x" #') * 64000)):
            with self.subTest(label):
                start = time.monotonic()
                res = run_hook(HOOK, post(bash_response(text + " AWS " + AWS_KEY)))
                self.assertLess(time.monotonic() - start, 5)
                self.assertNotIn(AWS_KEY, res.stdout)

    def test_the_saved_copy_of_a_large_output_is_redacted(self):
        with tempfile.TemporaryDirectory() as config:
            folder = os.path.join(config, "projects", "p", "s", "tool-results")
            os.makedirs(folder)
            saved = os.path.join(folder, "out.txt")
            with open(saved, "wb") as f:
                f.write(b"head\r\n\xff\xfe\n" + b"filler\n" * 5000
                        + b"tail " + AWS_KEY.encode() + b"\n")
            os.chmod(saved, 0o600)
            response = {**bash_response("head\nfiller\n"), "persistedOutputPath": saved,
                        "persistedOutputSize": "1"}
            res = run_hook(HOOK, post(response), env={"CLAUDE_CONFIG_DIR": config})
            self.assertTrue(res.allowed, res.stdout)  # the preview itself was clean
            with open(saved, "rb") as f:
                data = f.read()
            # Only the secret changes: line endings and undecodable bytes are kept.
            self.assertEqual(data, b"head\r\n\xff\xfe\n" + b"filler\n" * 5000
                             + b"tail " + REDACTED.encode() + b"\n")
            self.assertEqual(os.stat(saved).st_mode & 0o777, 0o600)
            self.assertEqual(os.listdir(folder), ["out.txt"])

    def test_only_saved_outputs_are_rewritten(self):
        with tempfile.TemporaryDirectory() as config, tempfile.TemporaryDirectory() as other:
            outside = os.path.join(other, "tool-results")
            os.makedirs(outside)
            inside_wrong = os.path.join(config, "hooks", "tool-results")
            os.makedirs(inside_wrong)
            for folder in (outside, inside_wrong):
                path = os.path.join(folder, "x.txt")
                with open(path, "w") as f:
                    f.write(AWS_KEY)
                response = {**bash_response("clean"), "persistedOutputPath": path}
                with self.subTest(folder=folder):
                    run_hook(HOOK, post(response), env={"CLAUDE_CONFIG_DIR": config})
                    with open(path) as f:
                        self.assertEqual(f.read(), AWS_KEY)

    def test_symlinks_out_of_the_saved_folder_are_not_followed(self):
        with tempfile.TemporaryDirectory() as config, tempfile.TemporaryDirectory() as other:
            folder = os.path.join(config, "projects", "p", "s", "tool-results")
            os.makedirs(folder)
            victim = os.path.join(other, "victim.txt")
            with open(victim, "w") as f:
                f.write(AWS_KEY)
            link = os.path.join(folder, "out.txt")
            os.symlink(victim, link)
            response = {**bash_response("clean"), "persistedOutputPath": link}
            run_hook(HOOK, post(response), env={"CLAUDE_CONFIG_DIR": config})
            with open(victim) as f:
                self.assertEqual(f.read(), AWS_KEY)
            self.assertTrue(os.path.islink(link))

    def test_the_bash_output_shape_is_kept(self):
        new = self.replacement(bash_response("a " + AWS_KEY, "b " + GITHUB_PAT))
        self.assertEqual(new, bash_response("a " + REDACTED, "b " + REDACTED))

    def test_nested_and_string_responses_are_walked(self):
        self.assertRedacted(f"plain string {AWS_KEY}", AWS_KEY)
        self.assertRedacted({"content": [{"text": f"x {GITHUB_PAT}"}]}, GITHUB_PAT)

    def test_stderr_is_redacted(self):
        new = self.assertRedacted(bash_response("ok", f"leak {AWS_KEY}"), AWS_KEY)
        self.assertEqual(new["stdout"], "ok")

    def test_clean_output_passes_through(self):
        for response in (
            {"stdout": "total 0\nREADME.md", "stderr": ""},
            {"stdout": "GITHUB_TOKEN is not set"},
            {"stdout": "sk-short"},
            # Code, comparisons and line breaks are not assignments.
            {"stdout": 'PUSH_KEY = re.compile(r"remote\\..+\\.push", re.I | re.S)'},
            {"stdout": "+INCLUDE_KEY = re.compile(r'include', re.I)"},
            {"stdout": 'API_KEY = os.environ["API_KEY"]'},
            {"stdout": "token = get_token()\nif API_KEY == expected:"},
            {"stdout": "DEPLOY_KEY\n= value on the next line"},
            # References to a secret, not the secret.
            {"stdout": "export GITHUB_TOKEN=$(gh auth token)"},
            {"stdout": "API_KEY=$API_KEY ./run\nDB_PASSWORD=${DB_PASSWORD}"},
            {"stdout": "AWS_SECRET=<your-secret-here>"},
            {"stdout": "git clone https://x-access-token:$GH_TOKEN@github.com/o/r"},
            {"stdout": "postgres://app:${PGPASS}@db/app"},
            {"stdout": "DB_PASSWORD = settings.get(\"db\")\nAPI_KEY = keys[0]"},
            {"stdout": "https://user@github.com/o/r.git and http://host:8080/path"},
            "AKIA too short",
            [],
            42,
        ):
            with self.subTest(response=response):
                res = run_hook(HOOK, post(response))
                self.assertTrue(res.allowed, res.stdout + res.stderr)

    def test_chezmoi_diff_of_the_hooks_passes_through(self):
        # The output that tripped the hook: a diff of git-safety.py's regex constants.
        diff = (
            "diff --git a/.claude/hooks/_hookio.py b/.claude/hooks/_hookio.py\n"
            "--- a/.claude/hooks/git-safety.py\n+++ b/.claude/hooks/git-safety.py\n"
            '@@ -78,6 +95,9 @@ PUSH_KEY = re.compile(r"remote\\..+\\.push", re.I | re.S)\n'
            ' MIRROR_KEY = re.compile(r"remote\\..+\\.mirror", re.I | re.S)\n'
            ' ALIAS_KEY = re.compile(r"alias\\..+", re.I | re.S)\n'
            " FORCING_KEYS = (PUSH_KEY, MIRROR_KEY, ALIAS_KEY)\n"
            '+INCLUDE_KEY = re.compile(r"include(?:if\\..+)?\\.path", re.I | re.S)\n'
            ' ENV_CONFIG_KEY = re.compile(r"GIT_CONFIG_KEY_\\d+=(.*)", re.S)\n'
            "verify ok\nlive git-safety.py matches master\n"
        )
        res = run_hook(HOOK, post(bash_response(diff)))
        self.assertTrue(res.allowed, res.stdout)

    def test_the_hook_source_passes_through(self):
        # Reading the hooks or their tests must not trip the hook.
        here = os.path.dirname(os.path.abspath(__file__))
        for path in (os.path.join(here, "..", "dot_claude", "hooks", "executable_" + HOOK),
                     os.path.join(here, "..", "dot_claude", "hooks", "executable_git-safety.py"),
                     __file__):
            with self.subTest(path=os.path.basename(path)), open(path) as f:
                res = run_hook(HOOK, post(bash_response(f.read())))
                self.assertTrue(res.allowed, res.stdout[:300])

    def test_pem_blocks_are_each_replaced(self):
        new = self.replacement(bash_response(f"a\n{PEM}\nb\n{PEM}\nc"))
        self.assertEqual(new["stdout"], f"a\n{REDACTED}\nb\n{REDACTED}\nc")

    def test_many_unterminated_pem_headers_finish_quickly(self):
        # grep output for key headers: a BEGIN on every line and no END. The hook
        # must finish well inside its timeout, or the output goes through as is.
        header = "-----BEGIN RSA " + "PRIVATE KEY-----"
        lines = "".join(f"src/f{i}.txt:{header}\n" for i in range(20000))
        start = time.monotonic()
        new = self.replacement(bash_response(lines + f"tail {AWS_KEY}"))
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(new["stdout"], lines + f"tail {REDACTED}")

    def write(self, path, content):
        return run_hook(HOOK, {"hook_event_name": "PreToolUse", "tool_name": "Write",
                               "tool_input": {"file_path": path, "content": content}})

    def test_edits_that_copy_redacted_text_in_are_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "client.py")
            with open(path, "w") as f:
                f.write(f"us = OpenAI(api_key='{OPENAI}')\n")
            notebook = os.path.join(tmp, "nb.ipynb")
            with open(notebook, "w") as f:
                cell = "openai.api_" + "key = " + repr(OPENAI)
                json.dump({"cells": [{"source": [cell]}]}, f)
            for tool, tool_input in (
                ("Edit", {"file_path": path, "old_string": "us = ",
                          "new_string": f"eu = OpenAI(api_key='{REDACTED}')\nus = "}),
                ("NotebookEdit", {"notebook_path": notebook, "cell_id": "c1",
                                  "new_source": f"openai.api_key = '{REDACTED}'"}),
                ("MultiEdit", {"file_path": path, "edits": [
                    {"old_string": "us", "new_string": "us_east"},
                    {"old_string": "us = ", "new_string": f"k = '{REDACTED}'\nus = "}]}),
            ):
                with self.subTest(tool=tool):
                    res = run_hook(HOOK, {"hook_event_name": "PreToolUse", "tool_name": tool,
                                          "tool_input": tool_input})
                    self.assertTrue(res.denied, res.stdout + res.stderr)
                    self.assertIn("redacted", res.reason)
            res = run_hook(HOOK, {"hook_event_name": "PreToolUse", "tool_name": "Edit",
                                  "tool_input": {"file_path": path, "old_string": "us",
                                                 "new_string": "us_east"}})
            self.assertTrue(res.allowed, res.stdout + res.stderr)

    def test_writing_redacted_text_over_real_values_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.sh")
            with open(path, "w") as f:
                f.write('export API_TOKEN="' + "fake" + '-value-12345"\n')
            res = self.write(path, f'export API_TOKEN="{REDACTED}"\nexport DEBUG=1\n')
            self.assertTrue(res.denied, res.stdout + res.stderr)
            self.assertIn("redacted", res.reason)

    def test_other_writes_are_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = os.path.join(tmp, "plain.txt")
            with open(plain, "w") as f:
                f.write("old\n")
            documented = os.path.join(tmp, "test_redact.py")
            with open(documented, "w") as f:
                f.write(f'REDACTED = "{REDACTED}"\n')
            for path, content in (
                (plain, "new\n"),                                   # no placeholder
                (os.path.join(tmp, "new.py"), f"x = '{REDACTED}'"),  # a new file
                (documented, f'REDACTED = "{REDACTED}"\n# more\n'),  # already has it
            ):
                with self.subTest(path=os.path.basename(path)):
                    res = self.write(path, content)
                    self.assertTrue(res.allowed, res.stdout + res.stderr)
        for payload in ({"hook_event_name": "PreToolUse", "tool_input": None},
                        {"hook_event_name": "PreToolUse", "tool_input": {"content": 1}}):
            with self.subTest(payload=payload):
                self.assertTrue(run_hook(HOOK, payload).allowed)

    def test_malformed_envelopes_are_allowed(self):
        for payload in ("", "not json", "[]", {"tool_name": "Bash"}):
            with self.subTest(payload=payload):
                res = run_hook(HOOK, payload)
                self.assertTrue(res.allowed, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
