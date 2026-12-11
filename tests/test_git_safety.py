"""Behavior tests for dot_claude/hooks/executable_git-safety.py."""
import os
import subprocess
import tempfile
import unittest

from hookrun import bash_payload, run_hook

HOOK = "git-safety.py"

# Keep the developer's git config out of both repo setup and the hook's own git calls.
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
}

VAULT_CIPHERTEXT = "$ANSIBLE_VAULT;1.1;AES256\n6132336437\n"


def git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True,
                   env={**os.environ, **GIT_ENV})


def make_repo(parent, branch):
    repo = os.path.join(parent, branch.replace("/", "-"))
    os.makedirs(repo)
    git(repo, "init", "-q", "-b", branch)
    return repo


def write(repo, path, text):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as fh:
        fh.write(text)


class GitSafetyTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.feature = make_repo(self.tmp, "feat/x")

    def tearDown(self):
        self._tmp.cleanup()

    def hook(self, command, cwd=None):
        return run_hook(HOOK, bash_payload(command, cwd or self.feature), env=GIT_ENV)

    def assertDenied(self, command, cwd=None, mentions=None):
        res = self.hook(command, cwd)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(res.denied, f"expected deny for {command!r}, got {res.stdout!r}")
        self.assertTrue(res.reason.startswith("blocked by git-safety hook: "), res.reason)
        if mentions:
            self.assertIn(mentions, res.reason)

    def assertAllowed(self, command, cwd=None):
        res = self.hook(command, cwd)
        self.assertTrue(res.allowed, f"expected silent allow for {command!r}: {res.stdout}{res.stderr}")


class CommitOnMainTest(GitSafetyTestCase):
    def setUp(self):
        super().setUp()
        self.main = make_repo(self.tmp, "main")

    def test_commit_on_main_is_denied(self):
        for command in (
            "git commit -m 'msg'",
            "git add . && git commit -m 'msg'",
            "git --no-pager commit -m 'msg'",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, cwd=self.main, mentions="'main'")

    def test_commit_on_master_is_denied(self):
        master = make_repo(self.tmp, "master")
        self.assertDenied("git commit -m 'msg'", cwd=master, mentions="'master'")

    def test_dash_c_repo_is_checked_instead_of_cwd(self):
        self.assertDenied(f"git -C {self.main} commit -m 'msg'", cwd=self.feature)
        self.assertAllowed(f"git -C {self.feature} commit -m 'msg'", cwd=self.main)

    def test_commit_on_feature_branch_is_allowed(self):
        self.assertAllowed("git commit -m 'msg'")

    def test_repo_opt_out_sentinel_allows_main(self):
        write(self.main, ".claude/allow-main-commits", "")
        self.assertAllowed("git commit -m 'msg'", cwd=self.main)


class SecretFilesTest(GitSafetyTestCase):
    def test_commit_with_staged_secret_is_denied(self):
        for path in (".env", "certs/server.pem", "id_ed25519", "aws-credentials.json"):
            with self.subTest(path=path):
                write(self.feature, path, "secret\n")
                git(self.feature, "add", path)
                self.assertDenied("git commit -m 'msg'", mentions=path)
                git(self.feature, "rm", "-q", "--cached", path)

    def test_commit_with_staged_example_file_is_allowed(self):
        write(self.feature, ".env.example", "KEY=REPLACE_ME\n")
        git(self.feature, "add", ".env.example")
        self.assertAllowed("git commit -m 'msg'")

    def test_encrypted_vault_is_allowed_and_plaintext_vault_denied(self):
        write(self.feature, "group_vars/vault.yml", VAULT_CIPHERTEXT)
        git(self.feature, "add", "group_vars/vault.yml")
        self.assertAllowed("git commit -m 'msg'")

        write(self.feature, "host_vars/vault.yml", "db_password: hunter2\n")
        git(self.feature, "add", "host_vars/vault.yml")
        self.assertDenied("git commit -m 'msg'", mentions="host_vars/vault.yml")

    def test_staged_blob_wins_over_encrypted_working_copy(self):
        write(self.feature, "vault.yml", "db_password: hunter2\n")
        git(self.feature, "add", "vault.yml")
        write(self.feature, "vault.yml", VAULT_CIPHERTEXT)
        self.assertDenied("git commit -m 'msg'", mentions="vault.yml")

    def test_commit_all_includes_unstaged_tracked_secret(self):
        write(self.feature, ".env", "KEY=1\n")
        git(self.feature, "add", ".env")
        git(self.feature, "commit", "-q", "-m", "seed")
        write(self.feature, ".env", "KEY=2\n")
        self.assertDenied("git commit -am 'msg'", mentions=".env")
        self.assertDenied("git commit --all -m 'msg'", mentions=".env")
        self.assertAllowed("git commit -m 'msg'")

    def test_git_add_of_literal_secret_path(self):
        for command in ("git add .env", "git add config/.env", "git add -f deploy.key",
                        "git add README.md id_rsa"):
            with self.subTest(command=command):
                self.assertDenied(command)
        for command in ("git add .env.example", "git add README.md", "git add ."):
            with self.subTest(command=command):
                self.assertAllowed(command)


class ForcePushTest(GitSafetyTestCase):
    def test_force_push_variants_are_denied(self):
        for command in (
            "git push --force",
            "git push -f origin main",
            "git push -uf origin feat/x",
            "git push --force-with-lease",
            "git push --force-with-lease=main:abc123",
            "git -c core.x=y push --force",
            "git fetch && git push -f",
            "git push origin +main",
            "git push origin +HEAD:main",
            "git push origin feat/x +refs/heads/main:refs/heads/main",
            "git -C /tmp push origin '+main'",
            "git push origin \\\n  +main",
            "git push \\\n  --force origin main",
            "git push origin \\\r\n  +main",
            "git log a\\\\\ngit push --force",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="force-push")

    def test_normal_push_is_allowed(self):
        for command in ("git push", "git push origin main", "git push -u origin feat/x",
                        "git push --tags", "git push origin HEAD:refs/heads/feat/x",
                        "git push origin main:+main"):
            with self.subTest(command=command):
                self.assertAllowed(command)


class DestructiveCommandTest(GitSafetyTestCase):
    def test_destructive_commands_are_denied(self):
        cases = [
            ("rm -rf build", "rm -rf"),
            ("rm -fr build", "rm -rf"),
            ("rm -r -f build", "rm -rf"),
            ("rm --recursive --force build", "rm -rf"),
            ("sudo /bin/rm -Rf /", "rm -rf"),
            ("\\rm -rf build", "rm -rf"),
            ("ls; rm -rf build", "rm -rf"),
            ("dd if=/dev/zero of=/dev/disk2", "dd"),
            ("mkfs.ext4 /dev/sdb1", "mkfs"),
            ("truncate -s 0 app.log", "truncate"),
            ("git reset --hard HEAD~1", "git reset --hard"),
            ("git clean -fd", "git clean"),
            ("git clean -f -x", "git clean"),
            ("psql -c 'DROP TABLE users'", "DROP TABLE"),
            ("mysql -e 'drop database prod'", "DROP TABLE"),
        ]
        for command, mentions in cases:
            with self.subTest(command=command):
                self.assertDenied(command, mentions=mentions)

    def test_lookalikes_are_allowed(self):
        for command in (
            "rm -r build",
            "rm -f build.log",
            "git reset --soft HEAD~1",
            "git clean -n",
            "git clean -f",
            "git commit -m 'fix rm -rf handling'",
            "git commit --message='document git reset --hard'",
            "grep -n 'DROP TABLE' schema.sql",
            "dd if=disk.img of=backup.img",
            "ls -la",
        ):
            with self.subTest(command=command):
                self.assertAllowed(command)


class FailOpenTest(GitSafetyTestCase):
    def test_malformed_envelopes_are_allowed(self):
        for payload in ("", "not json", "[]", "null", {"tool_input": {}},
                        {"tool_input": {"command": 42}},
                        {"tool_input": "git push --force"},
                        {"tool_input": ["rm -rf /"]}):
            with self.subTest(payload=payload):
                res = run_hook(HOOK, payload, env=GIT_ENV)
                self.assertTrue(res.allowed, res.stdout + res.stderr)

    def test_unparseable_quoting_fails_open(self):
        self.assertAllowed("rm -rf 'unterminated")


if __name__ == "__main__":
    unittest.main()
