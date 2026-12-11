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

    def test_abbreviated_force_and_mirror_options_are_denied(self):
        # git accepts any unambiguous prefix of a long option; each of these was
        # checked against git 2.54 (`--for`/`--forc` are ambiguous today, but would
        # force if --force-if-includes were ever renamed).
        for command in (
            "git push --force-w origin main",
            "git push --force-wi origin main",
            "git push --force-with origin main",
            "git push --force-with-l origin main",
            "git push --force-with=main:abc123 origin main",
            "git push --force-if-includes --force-with-lease origin main",
            "git push --forc origin main",
            "git push --for origin main",
            "git push --mirror",
            "git push --mirror origin",
            "git push --mirr",
            "git push --mi origin",
            "git push origin --mirror",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="force-push")

    def test_forcing_config_routes_are_denied(self):
        for command in (
            # One-off config on the push itself.
            "git -c remote.origin.push=+refs/heads/main:refs/heads/main push origin",
            "git -c remote.origin.push=+refs/heads/main:refs/heads/main push",
            "git -c Remote.origin.PUSH=+main push",
            "git -c remote.my.dotted.push=+main push",
            "git -c remote.origin.mirror push",
            "git -c remote.origin.mirror=true push origin",
            "git --config-env=remote.origin.push=REFSPEC push",
            "git --config-env remote.origin.push=REFSPEC push",
            "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.push "
            "GIT_CONFIG_VALUE_0=+main git push",
            "export GIT_CONFIG_PARAMETERS=\"'remote.origin.push'='+main'\" && git push",
            "git -c alias.yolo='push --force' yolo origin main",
            # A global option with a separate argument hid the subcommand.
            "git --attr-source HEAD push --force",
            "git --config-env core.x=HOME push --force",
            # Stored config that a later plain `git push` would use.
            "git config remote.origin.push '+refs/heads/*:refs/heads/*'",
            "git config --add remote.origin.push +refs/heads/main:refs/heads/main",
            "git config --global remote.origin.push +main",
            "git config set --append remote.origin.push +main",
            "git config --file .git/config remote.origin.push +main",
            "git config remote.origin.mirror true",
            "git config --bool remote.origin.mirror yes",
            "git remote add --mirror=push backup ../backup.git",
            "git remote add --mirror backup ../backup.git",
            "git remote add --mir=push backup ../backup.git",
            "git config alias.pf 'push --force-with-lease'",
            "git config alias.pf '!git push -f origin HEAD'",
            "git config --global alias.pm 'push --mirror'",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="force-push")

    def test_alias_calls_and_nested_shells_are_denied(self):
        for command in (
            # Aliases are expanded with their call arguments.
            "git -c alias.p=push p --force origin main",
            "git -c alias.p=push -c alias.pf='p --force' pf origin main",
            "git -c alias.p='!git push' p -f origin main",
            "git config alias.pf '!sh -c \"git push -f\"'",
            # A push run by another shell, eval, ssh or a substitution.
            "sh -c 'git push -f'",
            "bash -c 'git push 2>&1 --force'",
            "sh -c 'git push >/dev/null -f origin'",
            "echo a#b; bash -c 'git push -f'",
            "sudo -u deploy bash -c 'git push -f'",
            "bash -lc 'cd /tmp; git push --force'",
            "eval 'git push -f origin main'",
            "echo $(git push -f)",
            "ssh host 'cd repo && git push --force'",
            "git send-pack --force ../remote.git main",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="force-push")

    def test_stored_forcing_config_is_denied_at_push_time(self):
        git(self.feature, "config", "alias.p", "push")
        self.assertDenied("git p --force origin main", mentions="force-push")
        self.assertAllowed("git p origin main")

        git(self.feature, "config", "remote.backup.mirror", "true")
        self.assertAllowed("git push origin main")
        self.assertDenied("git push backup", mentions="remote.backup.mirror")
        self.assertDenied("git push", mentions="remote.backup.mirror")
        git(self.feature, "config", "--unset", "remote.backup.mirror")

        with open(os.path.join(self.feature, ".git", "config"), "a") as fh:
            fh.write('[remote "bare"]\n\tmirror\n')
        self.assertDenied("git push bare", mentions="remote.bare.mirror")

        cfg = os.path.join(self.tmp, "forcing.cfg")
        write(self.tmp, "forcing.cfg", '[remote "origin"]\n\tpush = +refs/heads/main:refs/heads/main\n')
        self.assertDenied(f"git -c include.path={cfg} push origin", mentions="force-push")
        self.assertDenied(f"GIT_CONFIG_GLOBAL={cfg} git push origin", mentions="force-push")
        self.assertAllowed("git push origin")

        git(self.feature, "config", "remote.origin.push", "+refs/heads/main:refs/heads/main")
        self.assertDenied("git push origin", mentions="remote.origin.push")
        self.assertDenied("git push --repo=origin", mentions="remote.origin.push")
        # Refspecs on the command line replace the configured ones.
        self.assertAllowed("git push origin main")

    def test_stored_config_is_read_after_cd_and_export(self):
        other = os.path.join(self.tmp, "other")
        git(self.tmp, "init", "-q", other)
        git(other, "config", "remote.origin.push", "+refs/heads/*:refs/heads/*")
        cfg = os.path.join(self.tmp, "mirror.cfg")
        write(self.tmp, "mirror.cfg", '[remote "origin"]\n\tmirror = true\n')
        for command in (
            f"cd {other} && git push",
            f"cd {self.tmp} && cd other && git push origin",
            f"export GIT_CONFIG_GLOBAL={cfg}; git push origin",
            f"export GIT_CONFIG_GLOBAL={cfg} && bash -c 'git push origin'",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="remote.origin")
        self.assertAllowed(f"cd {other} && git push origin main")
        self.assertAllowed(f"cd {self.tmp} && git status")

    def test_normal_push_is_allowed(self):
        for command in ("git push", "git push origin main", "git push -u origin feat/x",
                        "git push --tags", "git push origin HEAD:refs/heads/feat/x",
                        "git push origin main:+main", "git push --follow-tags",
                        "git push --no-verify origin main",
                        "timeout --foreground 60 git push origin main",
                        "git -c core.sshCommand='ssh -v' push origin main",
                        "git -c remote.origin.push=refs/heads/main:refs/heads/main push"):
            with self.subTest(command=command):
                self.assertAllowed(command)

    def test_non_forcing_config_is_allowed(self):
        for command in (
            "git config remote.origin.url git@github.com:x/y.git",
            "git config remote.origin.push refs/heads/main:refs/heads/main",
            "git config remote.origin.push",
            "git config --get remote.origin.push",
            "git config --get-all remote.origin.push '^\\+'",
            "git config --unset remote.origin.push",
            "git config --unset-all remote.origin.push '\\+.*'",
            "git config remote.origin.mirror",
            "git config remote.origin.mirror false",
            "git config alias.co checkout",
            "git config alias.pub 'push -u origin HEAD'",
            "git remote add origin git@github.com:x/y.git",
            "git remote add --mirror=fetch backup ../backup.git",
            "git remote -v",
            "git -c alias.p=push p origin main",
            "echo 'run git push -f yourself'",
            "git commit -m 'document why git push --force is blocked'",
            "bash -c 'git push origin main'",
            "git push --force-if-includes origin main",
            "git push --force-i origin main",
            "grep -rn 'git push -f' sh",
        ):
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
            ("bash -c 'rm -rf build'", "rm -rf"),
            ("sh -c 'cd /tmp && git reset --hard'", "git reset --hard"),
            ("git -c alias.r='reset --hard' r HEAD~1", "git reset --hard"),
            ("git -c alias.wipe='!rm -rf build' wipe", "rm -rf"),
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
            "echo 'never run rm -rf here'",
            "bash -c 'git status'",
            "grep -rn git src/",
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
