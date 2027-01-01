"""Behavior tests for dot_claude/hooks/executable_git-safety.py."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

from hookrun import HOOKS_DIR, HookResult, bash_payload, run_hook

HOOK = "git-safety.py"

# Keep the developer's git config out of both repo setup and the hook's own git calls.
# XDG_CONFIG_HOME matters too: git reads a global ignore from `$XDG_CONFIG_HOME/git/ignore`
# (by default `~/.config/git/ignore`) whatever GIT_CONFIG_GLOBAL says, and one that lists
# secret-shaped names makes the fixtures' own staging of such a file fail.
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "XDG_CONFIG_HOME": os.devnull,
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


def seed(repo):
    git(repo, "commit", "-q", "--allow-empty", "-m", "seed")


class GitSafetyTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.feature = make_repo(self.tmp, "feat/x")

    def tearDown(self):
        self._tmp.cleanup()

    def hook(self, command, cwd=None, ask=False):
        return run_hook(HOOK, bash_payload(command, cwd or self.feature), env=GIT_ENV,
                        args=["--ask"] if ask else [])

    def assertDenied(self, command, cwd=None, mentions=None, ask=False):
        res = self.hook(command, cwd, ask)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(res.denied, f"expected deny for {command!r}, got {res.stdout!r}")
        self.assertTrue(res.reason.startswith("blocked by git-safety hook: "), res.reason)
        if mentions:
            self.assertIn(mentions, res.reason)

    def assertAsked(self, command, cwd=None, mentions=()):
        """With --ask: one well-formed ask naming every reason in `mentions`."""
        res = self.hook(command, cwd, ask=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(res.asked, f"expected ask for {command!r}, got {res.stdout!r}")
        self.assertTrue(res.reason.startswith("git-safety hook: this needs your approval:\n- "),
                        res.reason)
        for text in [mentions] if isinstance(mentions, str) else mentions:
            self.assertIn(text, res.reason)
        return res.reason

    def assertAllowed(self, command, cwd=None, ask=False):
        res = self.hook(command, cwd, ask)
        self.assertTrue(res.allowed, f"expected silent allow for {command!r}: {res.stdout}{res.stderr}")

    def assertAllowedBothWays(self, command, cwd=None):
        self.assertAllowed(command, cwd)
        self.assertAllowed(command, cwd, ask=True)


class CommitOnMainTest(GitSafetyTestCase):
    def setUp(self):
        super().setUp()
        self.main = make_repo(self.tmp, "main")
        seed(self.main)  # a repository's first commit is allowed: see CommitOnMainFixesTest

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
        seed(master)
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
            "git --config-env=include.path=CFG push origin",
            "git --config-env=includeIf.gitdir:~/x/.path=CFG push origin",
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
        by_key = "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=include.path GIT_CONFIG_VALUE_0="
        self.assertDenied(f"{by_key}{cfg} git push origin", mentions="remote.origin.push")
        self.assertAllowed(f"{by_key}{os.devnull} git push origin")
        self.assertAllowed("git push origin")

        git(self.feature, "config", "remote.origin.push", "+refs/heads/main:refs/heads/main")
        self.assertDenied("git push origin", mentions="remote.origin.push")
        # A refspec naming no local ref pushes nothing.
        self.assertAllowed("git push origin main")
        git(self.feature, "commit", "-q", "--allow-empty", "-m", "seed")
        git(self.feature, "branch", "main")
        self.assertDenied("git push --repo=origin", mentions="remote.origin.push")
        # A refspec without a destination takes it, and the '+', from the stored one.
        self.assertDenied("git push origin main", mentions="remote.origin.push")
        self.assertDenied("git push origin refs/heads/main", mentions="remote.origin.push")
        self.assertDenied("git push origin feat/x main", mentions="remote.origin.push")
        self.assertDenied('git push origin "$(git branch --show-current)"',
                          mentions="remote.origin.push")
        self.assertDenied('b=main; git push origin "$b"', mentions="remote.origin.push")
        self.assertDenied('R=origin; git push "$R" main', mentions="force-push")
        self.assertDenied('git push "$R"', mentions="force-push")
        self.assertAllowed("git push origin feat/x")
        self.assertAllowed("git push origin HEAD")
        self.assertAllowed("git push origin main:main")

    def test_stored_refspec_rule_matches_what_git_does(self):
        remote = os.path.join(self.tmp, "remote.git")
        git(self.tmp, "init", "-q", "--bare", remote)
        git(self.feature, "remote", "add", "origin", remote)
        git(self.feature, "commit", "-q", "--allow-empty", "-m", "base")
        git(self.feature, "branch", "topic")
        git(self.feature, "update-ref", "refs/remotes/backup/topic", "topic")
        git(self.feature, "commit", "-q", "--allow-empty", "-m", "remote is ahead")
        for stored, refspec, forces in (
            ("+refs/heads/topic:refs/heads/main", "topic", True),
            ("+refs/heads/topic:refs/heads/main", "refs/heads/topic", True),
            ("+refs/heads/*:refs/heads/main*", "topic", True),
            ("+refs/heads/topic:refs/heads/main", "topic:main", False),
            ("+refs/heads/other:refs/heads/main", "topic:main", False),
            ("refs/heads/topic:refs/heads/main", "topic", False),
            ("+topic:main", "topic", False),
            ("+HEAD:refs/heads/main", "HEAD", False),
            ("+refs/heads/*:refs/heads/main*", "HEAD", False),
            ("+refs/tags/*:refs/heads/main*", "topic", False),
            ("+refs/heads/topic", "topic", False),
            ("+refs/heads/[t]opic:refs/heads/main", "topic", False),
            ("+refs/remotes/backup/*:refs/heads/main*", "backup/topic", True),
            ("+refs/heads/*:refs/heads/main*", "missing", False),
        ):
            with self.subTest(stored=stored, refspec=refspec):
                for dst in ("main", "maintopic"):
                    git(self.feature, "push", "-q", "origin", f"+HEAD:refs/heads/{dst}")
                git(self.feature, "config", "remote.origin.push", stored)
                push = subprocess.run(
                    ["git", "-C", self.feature, "push", "origin", refspec],
                    capture_output=True, text=True, env={**os.environ, **GIT_ENV})
                self.assertEqual("forced update" in push.stderr, forces, push.stderr)
                command = f"git push origin {refspec}"
                if forces:
                    self.assertDenied(command, mentions="remote.origin.push")
                else:
                    self.assertAllowed(command)

    def test_hook_never_runs_what_the_pending_command_names(self):
        marker = os.path.join(self.tmp, "marker")
        write(self.tmp, "bin/git", f"#!/bin/sh\necho ran > {marker}\n")
        os.chmod(os.path.join(self.tmp, "bin/git"), 0o755)
        fake = os.path.join(self.tmp, "bin")
        trace = f"[trace2]\n\tnormalTarget = {marker}\n\teventTarget = {marker}\n"
        write(self.tmp, "trace.cfg", trace)
        write(self.tmp, ".gitconfig", trace)
        trace_cfg = os.path.join(self.tmp, "trace.cfg")
        for command in (
            f"PATH={fake} git push origin",
            f"PATH={fake}:/usr/bin git push origin",
            f"export PATH={fake}; git push origin",
            f"env PATH={fake} git push origin",
            f"PATH={fake} git some-alias",
            f"GIT_TRACE={marker} git push origin",
            f"GIT_CONFIG_GLOBAL={trace_cfg} git push origin",
            f"HOME={self.tmp} git push origin",
        ):
            with self.subTest(command=command):
                self.assertAllowed(command)
                self.assertFalse(os.path.exists(marker), "the hook acted on the command's env")
        # The check itself still runs, with the hook's own git.
        git(self.feature, "config", "remote.origin.mirror", "true")
        self.assertDenied(f"PATH={fake} git push origin", mentions="remote.origin.mirror")

    def test_git_config_variable_does_not_hide_config(self):
        # Only `git config` obeys GIT_CONFIG; aliases and pushes ignore it.
        for command in (
            "GIT_CONFIG=/dev/null git -c alias.example=push example --force",
            "export GIT_CONFIG=/dev/null; git -c alias.example=push example --force",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="force-push")
        git(self.feature, "config", "remote.backup.mirror", "true")
        self.assertDenied("GIT_CONFIG=/dev/null git push backup", mentions="force-push")
        res = run_hook(HOOK, bash_payload("git push backup", self.feature),
                       env={**GIT_ENV, "GIT_CONFIG": os.devnull})
        self.assertTrue(res.denied, "GIT_CONFIG in the hook's own environment hid config")
        self.assertAllowed("GIT_CONFIG=/dev/null git push origin main")

    def test_alias_set_and_used_in_one_command(self):
        for command in (
            "git config alias.p push && git p --force",
            "git config --global alias.P push; git p -f origin main",
            "git config set alias.p push && git p --force",
            "git config alias.r 'reset --hard' && git r HEAD~1",
        ):
            with self.subTest(command=command):
                self.assertDenied(command)
        self.assertDenied('echo "$(git config alias.p push)"; git p --force')
        self.assertAllowed("git config alias.p push && git p origin main")
        self.assertAllowed("git config alias.st status && git st")

    def test_alias_written_elsewhere_does_not_hide_a_stored_one(self):
        other = make_repo(self.tmp, "other")
        git(self.feature, "config", "alias.p", "push --force")
        for command in (
            "git config --file /dev/null alias.p push && git p",
            "git config --global alias.p push && git p",
            f"git -C {other} config alias.p push && git p",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="force-push")

    def test_substitutions_are_judged_where_they_run(self):
        other = make_repo(self.tmp, "other")
        git(self.feature, "config", "remote.mir.mirror", "true")
        git(self.feature, "config", "alias.pf", "push --force")
        git(other, "config", "remote.oth.mirror", "true")
        for command in (
            f'echo "$(git push mir)"; cd {self.tmp}',
            f'out="$(git push mir 2>&1)"; cd {other} && echo "$out"',
            f'echo "$(git pf)"; cd {self.tmp}',
            f'cd {other} && echo "$(git push oth)"',
            'ROOT="$(cd .. && pwd)"; out="$(git push mir)"',
            f'echo "$(cd {other})" "$(git push mir)"',
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="force-push")
        self.assertAllowed(f'x="$(cd {other} && pwd)"; git push oth')

    def test_substitutions_in_double_quotes_are_checked(self):
        for command in (
            'echo "$(git push -f)"',
            'echo "`git push -f`"',
            'echo "done: $(git push -f origin main 2>&1) ok"',
            'OUT="$(git push --force)"',
            'echo "$(echo "a b" "$(echo (x) "$(git push -f)")")"',
            'echo "${OUT:-$(git push -f)}"',
            'echo "$(echo ")" \'(\' && git push -f)"',
            "echo \"it's $(git push -f)\"",
            "# don't worry\necho \"$(git push -f)\"  # it's fine",
            "bash -c 'echo \"$(git push -f)\"'",
            "git -c alias.p='!echo \"$(git push -f)\"' p",
            "cat <<'EOF'\nit's fine, isn't it\nEOF\necho \"$(git push -f)\"",
            "cat <<EOF.x\nhi\nEOF.x\necho \"$(git push -f)\"",
            "cat <<E\\OF\nhi\nEOF\necho \"$(git push -f)\"",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="force-push")
        for command, mentions in (
            ('echo "$(rm -rf build)"', "rm -rf"),
            ("""echo "$(psql -c 'DROP TABLE users')" """, "DROP TABLE"),
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions=mentions)

    def test_quoted_text_that_runs_nothing_is_allowed(self):
        for command in (
            "echo '$(git push -f)'",
            "echo '\"$(git push -f)\"'",
            "echo '`git push -f`'",
            'echo "\\$(git push -f)"',
            'echo "\\`git push -f\\`"',
            'git commit -m "explain why (git push -f) is blocked"',
            "git commit -m \"$(cat <<'EOF'\nDon't allow `git push -f`\n\n"
            "It's $(git push -f) that hurts.\nEOF\n)\"",
            "gh pr create --title x --body \"$(cat <<'EOF'\n- The \"odd\" rule: "
            "`git push -f`\n- (`rm -rf build` too)\nEOF\n)\"",
            "cat > notes.md <<'EOF'\nRun \"$(git push -f)\" yourself.\nEOF",
            "cat > notes.md <<'EOF.md'\nRun \"$(git push -f)\" yourself.\nEOF.md",
            "cat > notes.md <<\"END MSG\"\nRun \"$(git push -f)\" yourself.\nEND MSG",
        ):
            with self.subTest(command=command):
                self.assertAllowed(command)

    def test_everyday_substitutions_are_allowed(self):
        for command in (
            'cd "$(git rev-parse --show-toplevel)" && git status',
            'DIR="$(cd "$(dirname "$0")" && pwd)"; ls "$DIR"',
            'git push -u origin "$(git branch --show-current)"',
            'git log --oneline "$(git merge-base HEAD origin/main)"..HEAD',
            'echo "$((1 + 2)) files, $(ls | wc -l) total"',
            'echo "today is `date +%F`"',
            'for f in a b; do echo "$(basename "$f" .txt)"; done',
            'docker run --rm -v "$(pwd):/src" alpine ls',
            'VERSION="$(jq -r .version package.json)" && git tag "v$VERSION"',
        ):
            with self.subTest(command=command):
                self.assertAllowed(command)

    def test_stored_config_is_read_after_cd_and_export(self):
        other = os.path.join(self.tmp, "other")
        git(self.tmp, "init", "-q", "-b", "main", other)
        git(other, "commit", "-q", "--allow-empty", "-m", "seed")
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
        self.assertDenied(f"cd {other} && git push origin main", mentions="remote.origin")
        self.assertAllowed(f"cd {other} && git push origin main:main")
        self.assertAllowed(f"cd {self.tmp} && git status")

    def test_normal_push_is_allowed(self):
        for command in ("git push", "git push origin main", "git push -u origin feat/x",
                        "git push --tags", "git push origin HEAD:refs/heads/feat/x",
                        "git push origin main:+main", "git push --follow-tags",
                        "git push --no-verify origin main",
                        "timeout --foreground 60 git push origin main",
                        "git -c core.sshCommand='ssh -v' push origin main",
                        "git --config-env=http.extraHeader=HDR push origin main",
                        "GIT_SSH_COMMAND='ssh -i key' git push origin main",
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
            ("bash -c \"psql -c 'DROP TABLE users'\"", "DROP TABLE"),
            ('echo "$(rm -rf build)" # don\'t', "rm -rf"),
            ("""x="$(psql -c 'DROP TABLE users')" # it's gone""", "DROP TABLE"),
            ("ssh db \"psql app -c 'drop database prod'\"", "DROP TABLE"),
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
            "bash -c \"psql -c 'SELECT 1'\"",
            "bash -c \"grep -n 'DROP TABLE' schema.sql\"",
            "grep -rn git src/",
        ):
            with self.subTest(command=command):
                self.assertAllowed(command)


class CommitOnMainFixesTest(GitSafetyTestCase):
    """Each false positive passes, and the plain commit on a default branch next to
    it is still denied."""

    def setUp(self):
        super().setUp()
        self.main = make_repo(self.tmp, "main")
        seed(self.main)
        seed(self.feature)

    def test_first_commit_of_a_repository_is_allowed(self):
        fresh = make_repo(self.tmp, "master")
        self.assertAllowedBothWays("git add . && git commit -m 'Initial commit'", cwd=fresh)
        seed(fresh)
        self.assertDenied("git add . && git commit -m 'second'", cwd=fresh, mentions="'master'")

    def test_a_branch_with_no_commit_in_a_repository_with_history_is_denied(self):
        git(self.feature, "switch", "-q", "--orphan", "main")
        self.assertDenied("git commit -m 'msg'", mentions="'main'")
        self.assertDenied("git commit -m 'msg'", mentions="'main'", ask=True)

    def test_cd_decides_where_an_added_vault_file_is_read(self):
        other = make_repo(self.tmp, "other")
        write(other, "vault.yml", VAULT_CIPHERTEXT)
        self.assertAllowedBothWays(f"cd {other} && git add vault.yml")
        write(other, "vault.yml", "db_password: hunter2\n")
        write(self.feature, "vault.yml", VAULT_CIPHERTEXT)
        self.assertDenied(f"cd {other} && git add vault.yml", mentions="vault.yml")

    def test_cd_decides_which_repository_is_judged(self):
        self.assertAllowedBothWays(f"cd {self.feature} && git commit -m 'msg'", cwd=self.main)
        self.assertAllowedBothWays(f"cd {self.tmp} && git -C feat-x commit -m 'msg'", cwd=self.main)
        self.assertDenied(f"cd {self.main} && git commit -m 'msg'", mentions="'main'")
        self.assertDenied(f"cd {self.tmp} && git -C main commit -m 'msg'", mentions="'main'")
        # A directory the hook can't read is judged by where the command line starts.
        self.assertDenied('cd "$REPO" && git commit -m msg', cwd=self.main, mentions="'main'")
        # So is a `cd` that is not at the head of the line.
        self.assertDenied("mkdir -p new/dir && cd new/dir && git commit -m msg",
                          cwd=self.main, mentions="'main'")

    def test_missing_directory_is_not_judged_by_the_one_above_it(self):
        # git fails in a directory that is not there, so nothing is committed; the
        # repository above it has no say, as it never had.
        gone = os.path.join(self.main, "worktrees", "gone")
        self.assertAllowedBothWays("git commit -m msg", cwd=gone)
        self.assertAllowedBothWays("cd sub && git commit -m msg", cwd=gone)
        self.assertAllowedBothWays(f"git -C {gone} commit -m msg", cwd=self.feature)
        self.assertAllowedBothWays("git -C worktrees/gone commit -m msg", cwd=self.main)
        # The same for a -C the hook can't read: it is not the session's directory.
        self.assertAllowedBothWays('git -C "$WORKTREE" commit -m msg', cwd=self.main)
        self.assertAllowedBothWays('cd "$HOME" && git -C "$WORKTREE" commit -m msg',
                                   cwd=self.main)

    def test_opt_out_sentinel_is_found_from_a_subdirectory(self):
        os.makedirs(os.path.join(self.main, "src"))
        sub = os.path.join(self.main, "src")
        self.assertDenied("git commit -m 'msg'", cwd=sub, mentions="'main'")
        self.assertDenied("cd src && git commit -m 'msg'", cwd=self.main, mentions="'main'")
        write(self.main, ".claude/allow-main-commits", "")
        self.assertAllowedBothWays("git commit -m 'msg'", cwd=sub)
        self.assertAllowedBothWays("cd src && git commit -m 'msg'", cwd=self.main)

    def test_commit_on_the_default_branch_is_still_denied_around_a_switch(self):
        """The hook judges a commit by the branch checked out when it runs. It does
        not guess what a `git switch` or `git checkout` on the same line does to it."""
        other = make_repo(self.tmp, "other")
        git(self.main, "branch", "feat/existing")
        os.makedirs(os.path.join(self.main, "src"))
        write(self.main, "README.md", "x\n")
        git(self.main, "add", "README.md")
        git(self.main, "commit", "-q", "-m", "readme")
        for command in (
            # A new branch, or an existing one, then the commit.
            "git switch -c feat/y && git commit -m 'msg'",
            "git switch -c feat/y && git add . && git commit -m 'msg' 2>&1 | tail -3",
            "git checkout -b feat/y && git add . && git commit -m 'msg'",
            "git switch --create feat/y &&\n  git commit -m 'msg'",
            "git stash && git checkout -B feat/y origin/main && git stash pop && git commit -am x",
            "git switch feat/existing && git commit -m 'msg'",
            "git checkout feat/existing && git commit -m 'msg'",
            "cd src 2>/dev/null; git switch -c feat/y && git commit -m 'msg'",
            "# Branch, then commit\ngit switch -c feat/y && git commit -m 'msg'",
            "GIT_AUTHOR_NAME=x git switch -c feat/y && git commit -m 'msg'",
            # Away and back, with the way back hidden behind a redirection or `--`.
            "git switch -c feat/y && git checkout main 2>/dev/null && git commit -m 'msg'",
            "git switch -c feat/y && git switch main >/dev/null 2>&1 && git commit -m 'msg'",
            "git switch -c feat/y && git checkout main -- && git commit -m 'msg'",
            # Into a checkout on another branch, then onto its default branch.
            f"cd {self.feature} && git switch main && git commit -m 'msg'",
            f"cd {self.feature} && git checkout main && git add -A && git commit -m 'msg'",
            # The commit comes first.
            "git commit -m 'msg' && git switch -c feat/y",
            # Another repository's branch changed, not this one's.
            f"git -C {other} switch -c feat/y && git commit -m 'msg'",
            f"cd {other} && git switch -c feat/y && cd {self.main} && git commit -m 'msg'",
            # checkout of a path, not a branch.
            "git checkout README.md && git commit -m 'msg'",
            "git checkout -- feat/existing && git commit -m 'msg'",
            # Back on a default branch, or onto one.
            "git switch -c feat/y && git switch main && git commit -m 'msg'",
            "git checkout -b master && git commit -m 'msg'",
            # A branch name the hook can't read.
            'git switch -c "$BRANCH" && git commit -m msg',
            # Two names restore a file from the other branch and switch nothing.
            "git checkout feat/existing README.md && git commit -m 'msg'",
            # A switch that git may refuse (the name is taken, there is no such branch or
            # start point), with a commit that runs anyway after `;` or a newline.
            "git switch -c feat/existing; git add .; git commit -m 'msg'",
            "git checkout -b feat/existing\ngit commit -m 'msg'",
            "git switch feat/missing; git commit -m 'msg'",
            "git checkout -b feat/y origin/nope\ngit commit -m 'msg'",
            "git branch feat/y; git switch -c feat/y; git commit -m 'msg'",
            "git switch -c feat/y && git add .; git commit -m 'msg'",
            "git switch -c feat/y && git add . || true && git commit -m 'msg'",
            # A cd to a directory that is not there, before the switch.
            "cd nowhere 2>/dev/null; git switch -c feat/y && git commit -m 'msg'",
            # A switch inside a function, a loop or a block.
            "function go {\n  git switch -c feat/y\n}\ngit commit -m 'msg'",
            "for b in feat/y; do git switch -c feat/y; done; git commit -m 'msg'",
            # checkout with a patch option restores hunks and switches nothing.
            "git checkout -p feat/existing && git commit -m 'msg'",
            # A switch that is only a word of another command, or of a comment.
            "# git switch -c feat/y\ngit commit -m 'msg'",
            "# git checkout -b feat/y was run earlier\ngit commit -m 'msg'",
            "# next; git switch -c feat/y && git commit -m 'msg'",
            "ssh host git switch -c feat/y && git commit -m 'msg'",
            "docker exec app git checkout -b feat/y && git commit -m 'msg'",
            "echo git switch -c feat/y; git commit -m 'msg'",
            # One that runs in the background, in a subshell of its own.
            "git switch -c feat/y && npm run dev &\ngit commit -m 'msg'",
            # Another repository's, by --git-dir.
            f"git --git-dir={other}/.git --work-tree={other} switch -c feat/y && git commit -m x",
            # Back to the branch before, which the hook can't name.
            "git switch -c feat/y && git switch - && git commit -m 'msg'",
            "git checkout -b feat/y && git commit -m a && git checkout - && git commit -m b",
            "git switch -c feat/y && git switch @{-1} && git commit -m 'msg'",
            # A switch that may not have run, or ran in a subshell or a pipeline.
            "git switch -c feat/y || true; git commit -m 'msg'",
            "git switch -c feat/y | cat; git commit -m 'msg'",
            f"(cd {other} && git switch -c feat/y) && git commit -m 'msg'",
            f'cd "$OTHER" && git switch -c feat/y && cd {self.main} && git commit -m msg',
        ):
            with self.subTest(command=command):
                self.assertDenied(command, cwd=self.main, mentions="'main'")
                self.assertDenied(command, cwd=self.main, mentions="'main'", ask=True)

    def test_a_tilde_after_dash_c_is_not_expanded(self):
        # The hook hands `~/main` to git as it is; git finds no such directory and
        # the commit is allowed, as it always has been.
        self.assertDenied(f"git -C {self.main} commit -m msg")
        res = run_hook(HOOK, bash_payload("git -C ~/main commit -m msg", self.feature),
                       env={**GIT_ENV, "HOME": self.tmp})
        self.assertTrue(res.allowed, res.stdout + res.stderr)

    def test_a_cd_to_a_directory_that_cannot_be_entered_is_not_followed(self):
        shut = os.path.join(self.tmp, "shut")
        os.makedirs(shut)
        os.chmod(shut, 0)
        try:
            # The shell's cd fails and the commit lands in `main`.
            self.assertDenied(f"cd {shut}; git commit -m 'msg'", cwd=self.main,
                              mentions="'main'")
            self.assertDenied(f"cd {shut}\ngit commit -m 'msg'", cwd=self.main,
                              mentions="'main'", ask=True)
        finally:
            os.chmod(shut, 0o700)

    def test_a_cd_the_hook_cannot_follow_is_judged_from_the_start(self):
        os.makedirs(os.path.join(self.feature, "sub"))
        os.symlink(os.path.join(self.feature, "sub"), os.path.join(self.main, "link"))
        # Each of these commits in `main`, though the line names the feature checkout.
        for command in (
            f"cd /tmp && cd - && git commit -m 'msg'",
            f"cd {self.feature} && git status && cd - && git commit -m 'msg'",
            f"pushd {self.feature} && popd && git commit -m 'msg'",
            f"(git fetch && cd {self.feature} && git pull) && git commit -m 'msg'",
            f"(echo hi && cd {self.feature} && ls); git commit -m 'msg'",
            f"if true; then cd {self.feature}; fi; git commit -m 'msg'",
            f"cd {self.feature} || true; git commit -m 'msg'",
            f"cd {self.feature}/missing; git commit -m 'msg'",
            # The shell does not expand a quoted tilde, so the cd fails.
            'cd "~/elsewhere"; git commit -m msg',
            'cd "~/elsewhere"\ngit commit -m msg',
            # Two comments with apostrophes hide the second cd from a quote-aware split.
            f"cd {self.feature}\ntrue # don't\ncd {self.main} # it's\ngit commit -m msg",
            # ... or a `&`, which leaves bash in the directory the line started in.
            f"cd {self.feature} &&\n  # don't block the shell\n  npm run dev &\n"
            "git commit -m msg\n# it's done",
            f"cd {self.feature} && npm run dev & # 5\" wide\ngit commit -m msg\n# 6\" tall",
            # A `&` the hook's splitters cannot see: nested quotes in a substitution.
            f"cd {self.feature} && echo \"last: $(grep -c \"don't\" f.txt)\" && sleep 0 &\n"
            "git commit -m msg\necho \"$(grep -c \"can't\" f.txt)\"",
            f"cd {self.feature} && echo \"$(grep -c \"don't\" f.txt)\" && sleep 0 &\n"
            "git commit -m msg\n# it's done",
            # ... and a plain one: bash leaves the shell where the line started.
            f"cd {self.feature} && npm run dev &\ngit commit -m msg",
            # Another repository named where only the shell sees it.
            f"cd {self.feature} && echo \"$(grep -c \"don't\" f.txt)\" && "
            f"export GIT_DIR={self.main}/.git\ngit commit -m msg\necho \"$(grep \"can't\" f.txt)\"",
            # A path through a directory that is not there: the shell's cd fails.
            f"cd {self.main}/gone/../../{os.path.basename(self.feature)}; git commit -m msg",
            f"cd {self.feature}/gone/..\ngit commit -m msg",
            # `..` at all: a shell resolves it by name, the file system through a link.
            f"cd {self.main}/link/..; git commit -m msg",
            # Only the one absolute cd at the head of a line is followed: not a
            # relative one, a quoted one, a later one, or one after a comment line.
            f"cd ../{os.path.basename(self.feature)} && git commit -m 'msg'",
            f'cd "{self.feature}" && git commit -m msg',
            f"test -d . && cd {self.feature} && git add . && git commit -m 'msg'",
            f"ls; cd {self.feature}; git status | head; git commit -m 'msg'",
            f"# Commit in the feature checkout\ncd {self.feature}\ngit commit -m 'msg'",
            f"cd {self.feature} 2>/dev/null && git commit -m 'msg'",
            # A word that moves the directory or the branch, anywhere in the text.
            f"cd {self.feature} && git commit -m 'Fix the checkout flow'",
            f"cd {self.feature} && git commit -m 'msg' && popd",
            f"cd {self.feature} && chdir {self.main} && git commit -m 'msg'",
            # The cd runs only if the command before it succeeds; the commit runs anyway.
            f"test -f flag && cd {self.feature}; git commit -m 'msg'",
            f"test -f flag && cd {self.feature} && ls\ngit commit -m 'msg'",
            "test -f flag && git switch -c feat/y; git commit -m 'msg'",
            # Quoted text that only looks like a cd or a switch.
            f'echo "; cd {self.feature} ;"; git commit -m msg',
            'echo "; git switch -c feat/y ;"; git commit -m msg',
            # The cd runs in the background list's subshell, not in the line's shell.
            f"cd {self.feature} && npm run dev &\ngit commit -m 'msg'",
            f"cd {self.feature} && npm run dev > log 2>&1 &\nsleep 2\ngit commit -m 'msg'",
            f"cd {self.feature} && npm run dev & git commit -m 'msg'",
            # A cd in a comment.
            f"# cd {self.feature}\ngit commit -m 'msg'",
            f"# first; cd {self.feature}\ngit commit -m 'msg'",
            # Through a link and back by name: the shell is in `main` again.
            "cd link && cd .. && git commit -m 'msg'",
            # A cd inside a function that is never called.
            f"function go {{\n  cd {self.feature}\n}}\ngit commit -m 'msg'",
            # A commit aimed back at this repository from the other directory.
            f"cd {self.feature} && GIT_DIR={self.main}/.git GIT_WORK_TREE={self.main} "
            "git commit -m 'msg'",
            f"cd {self.feature} && export GIT_DIR={self.main}/.git && git commit -m 'msg'",
            f"cd {self.feature} && git --git-dir={self.main}/.git --work-tree={self.main} "
            "commit -m 'msg'",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, cwd=self.main, mentions="'main'")
                self.assertDenied(command, cwd=self.main, mentions="'main'", ask=True)
        # The one cd the hook follows: absolute, first on the line.
        for command in (
            f"cd {self.feature} && git add . && git commit -m 'msg'",
            f"cd {self.feature}\ngit add .\ngit commit -m 'msg'",
            f"cd {self.feature}; git status | head; git commit -m 'msg'",
            f"cd {self.feature} && git commit -m 'Fix the widget' 2>&1 | tail -3",
            # A `#` inside a quoted message is text, and a plain comment is no trouble.
            f"cd {self.feature} && git commit -m \"Fix #12, don't retry\"",
            f"cd {self.feature} && git add .  # stage everything\ngit commit -m 'msg'",
            f"  cd {self.feature} && git diff --quiet || git commit -m 'msg'",
        ):
            with self.subTest(command=command):
                self.assertAllowedBothWays(command, cwd=self.main)
        # And where the hook can't follow, it does not deny more than it did either.
        for command in (
            f"(cd {self.main} && git status); git commit -m 'msg'",
            f"cd {self.main} && cd - && git commit -m 'msg'",
        ):
            with self.subTest(command=command):
                self.assertAllowedBothWays(command, cwd=self.feature)


class StagedDeletionTest(GitSafetyTestCase):
    """A commit that deletes or stops tracking a secret-shaped file is denied like one
    that adds it. The hook reads the index before the line runs, and the same line can
    bring the file back: `git commit <path>` and `git add -f` read it from disk."""

    def setUp(self):
        super().setUp()
        write(self.feature, ".env", "KEY=1\n")
        git(self.feature, "add", ".env")
        git(self.feature, "commit", "-q", "-m", "a secret that should never have been here")

    def test_staged_deletion_of_a_secret_file_is_denied(self):
        git(self.feature, "rm", "-q", "--cached", ".env")
        for ignored in (False, True):
            if ignored:
                write(self.feature, ".gitignore", ".env\n")
            for command in (
                "git commit -m 'stop tracking .env'",
                "git commit -m 'msg' .",
                "git commit -m 'msg' .env .gitignore",
                "git add . && git commit -m 'msg'",
                "git add -f . && git commit -m 'msg'",
            ):
                with self.subTest(command=command, ignored=ignored):
                    self.assertDenied(command, mentions=".env")
                    self.assertDenied(command, mentions=".env", ask=True)

    def test_deletion_of_a_file_gone_from_disk_is_denied(self):
        os.remove(os.path.join(self.feature, ".env"))
        self.assertDenied("git commit -am 'remove .env'", mentions=".env")
        self.assertDenied("echo K=v > .env && git add . && git commit -am 'msg'", mentions=".env")
        git(self.feature, "rm", "-q", ".env")
        self.assertDenied("git commit -m 'remove .env'", mentions=".env")
        self.assertDenied("cp .env.example .env && git commit -m 'msg' .env", mentions=".env")


class DestructiveFixesTest(GitSafetyTestCase):
    def test_truncate_inside_another_word_is_allowed(self):
        self.assertAllowedBothWays("python3 -c 'f.truncate(0)'")

    def test_truncate_and_mkfs_as_a_command_still_block(self):
        for command in (
            "truncate -s 0 app.log",
            "sudo truncate -s 0 app.log",
            "LC_ALL=C truncate -s 0 app.log",
            "find . -name '*.log' | xargs truncate -s 0",
            "if [ -f app.log ]; then truncate -s 0 app.log; fi",
            "for f in *.log; do truncate -s 0 $f; done",
            "ssh host 'truncate -s 0 /var/log/app.log'",
            "ssh host truncate -s 0 /var/log/app.log",
            "bash -c 'truncate -s 0 app.log'",
            # Run by another command.
            "find . -name '*.log' -exec truncate -s 0 {} +",
            "docker exec app truncate -s 0 /var/log/app.log",
            "kubectl exec pod -- truncate -s 0 /var/log/app.log",
            "eval truncate -s 0 app.log",
            "grep -l ERROR *.log | xargs truncate -s 0",
            "grep -q x notes.md && truncate -s 0 notes.md",
            # As any word, a text search's included: the hook does not tell a word
            # that is searched for from one that is run.
            "grep truncate notes.md",
            "git log --oneline | grep -i truncate",
            "# don't wait\ngrep -q x f.txt & truncate -s 0 app.log",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="truncate")
                self.assertAsked(command, mentions="truncate")
        for command in (
            "mkfs.ext4 /dev/sdb1",
            "sudo mkfs.ext4 /dev/sdb1",
            "sudo -n /sbin/mkfs -t ext4 /dev/sdb1",
            "ssh host 'sudo mkfs.xfs /dev/sdb1'",
            "find /dev -name sdb1 -exec mkfs.ext4 {} ;",
            "docker run --privileged image mkfs.ext4 /dev/sdb1",
            "grep -q sdb1 /proc/partitions && mkfs.ext4 /dev/sdb1",
            "rg -n mkfs docs/",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="mkfs")
                self.assertDenied(command, mentions="mkfs", ask=True)

    def test_dd_to_a_device_that_is_not_a_disk_is_allowed(self):
        for command in (
            "dd if=/dev/urandom of=/dev/null bs=1m count=10",
            "dd if=disk.img of=/dev/stdout | gzip > disk.img.gz",
            "dd if=big.bin of=/dev/null status=progress",
        ):
            with self.subTest(command=command):
                self.assertAllowedBothWays(command)
        for command in (
            "dd if=/dev/zero of=/dev/disk2",
            "sudo dd if=image.iso of=/dev/sda bs=4M",
            "dd if=/dev/zero of=/dev/nullb0",
            "dd if=/dev/zero of=/dev/null/../disk2",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="dd")
                self.assertDenied(command, mentions="dd", ask=True)

    def test_git_clean_with_force_is_gated_even_as_a_dry_run(self):
        self.assertAllowedBothWays("git clean -n")
        for command in (
            "git clean -fd", "git clean -f -x", "git clean -ffdx",
            # The hook does not read -n: a word of that shape can be -e's pattern,
            # another command's option, or part of a comment.
            "git clean -nfd", "git clean -fd -n", "git clean -fdx --dry-run",
            "git clean -fd  # previewed with -n first",
            "git clean -fdx  # after checking --dry-run",
            "# don't wait\ngit clean -fd & echo -n hi",
            "git clean -fd -e.env", "git clean -fd -e notes",
            "sudo -n git clean -fdx", "nice -n 10 git clean -fd",
            "ls | xargs -n1 -I{} git -C {} clean -fdx", "git clean -fd -- -n",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="git clean")
                self.assertAsked(command, mentions="git clean")


# The two false alarms from the hook's log of 2027-01-01, shortened around the parts
# that set them off: unbalanced quotes in here-documents before a plain push and a
# `pgrep -fl`, and notes that mention the delete.
LOGGED_PUSH = """S=/tmp/s; cd $S/m14; python3 - <<'E'
def sub(p,*pairs):
    for a,b in pairs:
        assert a in s,(p,a)
sub('Names.cs',('''        public override string ToString()
            return $"{char.ToUpperInvariant(name[0])}{name.Substring(1)}: {Count} a minute";''',
'''        /// <param name="withSpeed">With how many a machine makes.</param>'''))
E
zsh ../build14.sh; zsh ../ts.sh "A~FirstTests|B~SecondTests" | tail -2 | cut -c1-200; git commit -qaF - <<'E'
Make the panel's buttons fit, and give the page what it needs
E
git push -q; cd /tmp/b; git fetch -q; git merge -q --ff-only 'feat/x@{upstream}' 2>&1|tail -1; \
just build 2>&1 | grep "error CS\\|Exception" | grep -v grep; pgrep -fl "MacOS/Some App"; ls Logs/9*
"""
LOGGED_NOTE = """M=/tmp/memory; cat > $M/avoid-permission-prompts.md <<'X'
---
name: avoid-permission-prompts
---
The prompts came from `git-safety.py --ask`, which asks before `rm -rf` and force pushes.
- Clear scratch with `sweep-scratch.py --clear <path>...`, never `rm -rf`. "use no commands" was not enough.
- An apostrophe in a message made the hook read a later `pgrep -fl` as a forced push. Don't edit it.
X
echo "- [Avoid prompts](avoid-permission-prompts.md) - no \\`rm -rf\\`, messages in files; brief helpers" >> $M/MEMORY.md
cat >> /tmp/s/brief-helpers.md <<'X'
- Never use `rm -rf` or any recursive forced delete: it stops and waits for a person.
X
S=/tmp/s; sed "s#$S/m14#/tmp/b#" $S/build14.sh > $S/main.sh; zsh $S/main.sh
"""

DELETES = ("rm -rf build", "rm -fr build", "rm -r -f build", "rm --recursive --force build")
FORCE_PUSHES = ("git push -f", "git push --force", "git push --force-with-lease",
                "git push origin +main")
DANGEROUS = tuple((c, "rm -rf") for c in DELETES) + tuple((c, "force-push") for c in FORCE_PUSHES)


class DataTextTest(GitSafetyTestCase):
    """Text a command only prints or stores is not read as commands."""

    def test_logged_false_alarms_are_allowed(self):
        self.assertAllowedBothWays(LOGGED_PUSH)
        self.assertAllowedBothWays(LOGGED_NOTE)

    def test_the_same_lines_still_ask_for_the_real_thing(self):
        self.assertAsked(LOGGED_PUSH.replace("git push -q;", "git push -qf;"), mentions="force-push")
        self.assertAsked(LOGGED_PUSH + "git push --force\n", mentions="force-push")
        self.assertAsked(LOGGED_NOTE + "rm -rf build\n", mentions="rm -rf")
        self.assertAsked(LOGGED_NOTE.replace("sed ", "rm -fr build; sed "), mentions="rm -rf")

    def test_text_that_is_only_stored_or_printed_is_allowed(self):
        for danger, _ in DANGEROUS:
            for template in (
                "cat > notes.md <<'EOF'\nNever run\n{}\nit's gone.\nEOF",
                "cat >> docs/runbook.md <<EOF\n{}\nEOF\ngit status",
                "cat <<-'EOF' > notes.md\n\t{}\n\tEOF\nls -l",
                "cat > a.md <<'A' && cat > b.md <<'B'\n{}\nA\n{}\nB\nls",
                "tee notes.md <<'EOF' | head -3\n{}\nEOF",
                "cat <<'EOF'\n{}\nEOF",
                "cat > cleanup.sh <<'EOF'\n#!/bin/sh\n{}\nEOF\nchmod +x cleanup.sh; ls -l",
                "cat > notes.md <<'EOF'\n{}\nEOF\nbash other.sh; npm test",
                "cat > \"$F\" <<'EOF'\n{}\nEOF\ncat \"$F\"; echo done",
                "git commit -F - <<'EOF' && echo done\n{}\nEOF",
                "cat > body <<'EOF'\n{}\nEOF\ngit add . && git commit -F body && echo done",
                "cat > ci.yml <<'EOF'\n- run: {}\nEOF\ncat ci.yml | head",
                "git commit -m \"$(cat <<'EOF'\n{}\nEOF\n)\" && echo done",
                "cat > msg.txt <<'EOF'\n{}\nEOF\ngit commit -F msg.txt && git log -1",
                "cat > body.md <<'EOF'\n{}\nEOF\ngh pr create --title x --body-file body.md",
                "git commit -F - <<'EOF'\nDon't\n{}\nEOF\ngit push; pgrep -fl x",
                "git commit -m \"$(cat <<'EOF'\nDon't\n{}\nEOF\n)\"",
                "git commit -m 'Explain it\n\n{}\n\nDone'",
                'git commit -m "first; {}; last" && git push',
                'gh pr create --title x --body "one\n{}\ntwo"',
                "echo 'one; {}; two' >> notes.md",
                "grep -nE 'a|{}|b' notes.md | head",
                "x=`date`; cat > notes.md <<'EOF'\n{}\nEOF",
                "cat > notes.md 2>/dev/null <<'EOF'\n{}\nEOF",
                "ls  # not this: {}",
                "ls # don't\n# {}\ngit push; pgrep -f x # it's",
            ):
                command = template.replace("{}", danger)
                with self.subTest(command=command):
                    self.assertAllowed(command, ask=True)

    def test_a_flag_counts_only_for_its_own_command(self):
        for joint in ("; ", " && ", " || ", " | ", " & ", "\n", "\r\n"):
            for left, right in (("git push", "pgrep -fl x"), ("git push -q", "tail -f log"),
                                ("rm -r build", "pgrep -f x"), ("git push origin main", "date +%s")):
                with self.subTest(joint=joint, left=left):
                    self.assertAllowed(left + joint + right, ask=True)
                    self.assertAllowed(right + joint + left, ask=True)
            self.assertAsked("git status" + joint + "git push -f", mentions="force-push")
            self.assertAsked("rm -rf build" + joint + "ls", mentions="rm -rf")
        self.assertAsked("git push 2>&1 -f", mentions="force-push")
        self.assertAsked("git push &>log -f", mentions="force-push")


class TextThatRunsTest(GitSafetyTestCase):
    """Text that a shell ends up running asks, whatever carries it there."""

    def test_dangerous_commands_ask_wherever_they_run(self):
        templates = (
            "{}",
            "echo \"it's\" && {}; echo 'a \"b'",
            "(cd x && {})",
            "if true; then {}; fi",
            "bash -c '{}'", 'sh -c "true && {} && ls"', "zsh -c 'ls; {}'", "eval '{}'",
            "ssh host '{}'", 'docker exec app sh -c "true && {} && ls"',
            "bash <<'EOF'\n{}\nEOF", "sh <<EOF\n{}\nEOF", "zsh -s <<-EOF\n\t{}\n\tEOF",
            "ssh host <<'EOF'\necho \"it's\"\n{}\nEOF", "sudo bash <<'EOF'\n{}\nEOF",
            "xargs -I{x} sh -c '{x}' <<'EOF'\n{}\nEOF",
            "bash <<'EOF'\n# don't\n{}\nEOF\ngit status",
            "eval \"$(cat <<'EOF'\n{}\nEOF\n)\"", "bash -c \"$(cat <<'EOF'\n{}\nEOF\n)\"",
            "cat <<'EOF' | sh\n{}\nEOF", "cat <<'EOF' | ssh host bash\n{}\nEOF",
            "cat <<'EOF' | tee x.sh | bash\n{}\nEOF", "(cat <<'EOF'\n{}\nEOF\n) | sh",
            "bash <<< '{}'", 'zsh <<< "{}"', "echo '{}' | bash", "printf 'ls\\n{}\\n' | sh",
            "echo '{}' | xargs -I{x} sh -c '{x}'", "echo 'ls; {}; ls' | ssh host",
            "echo $({})", 'echo "$({})"', "echo `{}`", 'echo "`{}`"',
            'git commit -m "x $({}) y"', "x=$(\n{}\n)",
            "cat > notes.md <<EOF\nit's $({}) here\nEOF", "cat > notes.md <<EOF\n`{}`\nEOF",
            "git commit -F - <<EOF\n\"$({})\"\nEOF",
        )
        for danger, mentions in DANGEROUS:
            for template in templates:
                command = template.replace("{}", danger)
                with self.subTest(command=command):
                    self.assertAsked(command, mentions=mentions)

    def test_a_file_written_and_run_on_one_line_asks(self):
        for run in (
            "bash x.sh", "./x.sh", "sh /tmp/w/x.sh", ". x.sh", "source x.sh", "zsh < x.sh",
            "cat x.sh | sh", "chmod +x x.sh && ./x.sh", "sudo bash x.sh", "ssh host < x.sh",
            "bash *.sh", "for f in *.sh; do bash $f; done", 'bash "$F"', "ls *.sh | xargs bash",
            "find . -name '*.sh' -exec sh {} ;", "f=x.sh; bash $f", 'bash -c "$(cat x.sh)"',
            "mv x.sh y.sh; bash y.sh", "cat x.sh > y.sh; bash y.sh", "bash <<'E'\n./x.sh\nE",
            "bash -c './x.sh'", "bash x.sh 2>&1 | grep -v -e hint -e '^  - '",
            "cat > y.sh <<'E'\nbash x.sh\nE\nbash y.sh", "echo 'bash x.sh' > y.sh; bash y.sh",
            "echo './x.sh' | sh",
        ):
            for write_it in ("cat > x.sh <<'EOF'\n#!/bin/sh\nrm -rf build\nEOF\n",
                             "cd /tmp/w && cat > /tmp/w/x.sh <<'EOF'\nit's\nrm -rf build\nEOF\n",
                             "tee x.sh >/dev/null <<'EOF'\nrm -rf build\nEOF\n",
                             "echo 'ls; rm -rf build; ls' > x.sh; "):
                with self.subTest(command=write_it + run):
                    self.assertAsked(write_it + run, mentions="rm -rf")

    def test_output_that_is_handed_on_asks(self):
        # Only standard output sent to a file is out of the way of what comes next.
        for redirect in ("", " 2>/dev/null", " 2>e.log", " 2>&1", " >/dev/stdout"):
            for source in ("cat" + redirect + " <<'EOF'\nrm -rf build\nEOF\n",
                           "echo 'ls; rm -rf build; ls'" + redirect + "\n"):
                for template in ('eval "$({})"', 'bash -c "$({})"', 'ssh host "$({})"',
                                 'x=$({}); eval "$x"', "({}) | sh", "{ {}} | sh",
                                 "if true; then {}fi | sh",
                                 'git commit -m "$(eval "$({})")"'):
                    command = template.replace("{}", source)
                    with self.subTest(command=command):
                        self.assertAsked(command, mentions="rm -rf")
        self.assertAsked("printf -v x 'ls; rm -rf build; ls'; eval \"$x\"", mentions="rm -rf")

    def test_other_ways_to_write_or_run_a_file_ask(self):
        body = " <<'EOF'\nrm -rf build\nEOF\n"
        for command in (
            "sort -o x.sh" + body + "bash x.sh", "uniq - x.sh" + body + "bash x.sh",
            "cat >! x.sh" + body + "bash x.sh", "exec > x.sh; cat" + body + "bash x.sh",
            "cat > x.sh" + body + "cat x.sh | tee y.sh; sh y.sh",
            "cat > x.sh" + body + "tee y.sh < x.sh; sh y.sh",
            "cat > x.sh" + body + "sort -o y.sh x.sh; sh y.sh",
            "cat > x.sh" + body + "{ cat x.sh; } | sh",
            "cat > x.sh" + body + "if true; then cat x.sh; fi | sh",
            "cat > x.sh" + body + "bash X.sh",
            "cat > x.sh" + body + "GIT_EDITOR=./x.sh git commit --amend",
            "cat > x.sh" + body + "GIT_PAGER=./x.sh git log",
            "cat > x.sh" + body + "rg --pre ./x.sh foo",
            "cat > w/x.sh" + body + "bash $(find w -type f)",
            "cat > w/x.sh" + body + "bash -c 'cd w && sh *'",
            "cat > w/x.sh" + body + "run-parts w",
            "cat > scripts/clean.sh" + body + "npm run clean",
            "cat > Dockerfile <<'EOF'\nRUN true && rm -rf build\nEOF\ndocker build .",
            "bash <<'A'\ncat > x.sh" + body + "A\nbash x.sh",
        ):
            with self.subTest(command=command):
                self.assertAsked(command, mentions="rm -rf")

    def test_a_script_or_tool_file_asks_when_something_else_runs(self):
        for path, run in (
            ("scripts/clean.sh", "./build.sh"), ("scripts/clean.sh", "bash deploy.sh"),
            ("env.sh", "source ~/.zshrc"), ("scripts/clean.sh", "make clean"),
            ("compose.yaml", "docker compose up -d"), ("docker-compose.yml", "docker compose up"),
            ("Rakefile", "rake clean"), ("mk/clean.mk", "make clean"), ("package.json", "npm ci"),
            ("clean.just", "just clean"), ("mise.toml", "mise run clean"), ("tox.ini", "tox"),
            ("Makefile.inc", "make clean"), ("lib/common", "./build.sh"),
            (".github/workflows/ci.yml", "act"), ("roles/x/tasks/main.yml", "ansible-playbook s.yml"),
            ("CMakeLists.txt", "cmake ."), ("clean.sh", "GIT_EDITOR=./build.sh git commit"),
            ("\"$F\"", "git commit -m x"), ("\"$F\"", "bash \"$F\""), ("\"$F\"", "./build.sh"),
        ):
            with self.subTest(path=path, run=run):
                self.assertAsked(f"cat > {path} <<'EOF'\nx:\n\trm -rf build\nEOF\n{run}",
                                 mentions="rm -rf")
        self.assertAsked("HOOK=.git/hooks/pre-commit\ncat > \"$HOOK\" <<'EOF'\nrm -rf build\nEOF\n"
                         "chmod +x \"$HOOK\"", mentions="rm -rf")
        self.assertAsked("cat > bin/wipe <<'EOF'\n#!/bin/sh\nrm -rf build\nEOF\nnpm run clean",
                         mentions="rm -rf")

    def test_commands_taken_out_of_the_line_keep_its_state(self):
        forcing = make_repo(self.tmp, "forcing")
        git(forcing, "config", "remote.origin.mirror", "true")
        for command in (
            "git config alias.p push && echo \"$(git p --force)\"",
            "git config alias.p push\nbash <<'EOF'\ngit p --force\nEOF",
            f"cd {forcing} && bash <<'EOF'\ngit push\nEOF\ncd {self.tmp}",
            f"cd {forcing} && echo \"$(git push)\"; cd {self.tmp}",
            f"(cd {forcing} && cat <<'EOF' | sh\ngit push\nEOF\n); cd {self.tmp}",
        ):
            with self.subTest(command=command):
                self.assertAsked(command, mentions="force-push")
        for command in ("psql -c \"$(echo 'DROP TABLE users')\"",
                        "psql -c \"$(cat <<'EOF'\nDROP TABLE users;\nEOF\n)\""):
            with self.subTest(command=command):
                self.assertAsked(command, mentions="DROP TABLE")

    def test_an_unquoted_body_runs_its_substitutions_whatever_reads_it(self):
        for command in ("bash <<EOF\n# $(rm -rf build)\nEOF",
                        "python3 - <<EOF\nit's \"$(rm -rf build)\" don't\nEOF",
                        "cat > n.md <<\\\nEOF\n$(rm -rf build)\nEOF"):
            with self.subTest(command=command):
                self.assertAsked(command, mentions="rm -rf")

    def test_a_script_hidden_by_a_copy_still_meets_the_commit_rule(self):
        main = make_repo(self.tmp, "main")
        seed(main)
        self.assertDenied("cat > x.sh <<'EOF'\ngit commit -m one\nEOF\n"
                          "cat x.sh | tee y.sh; sh y.sh", cwd=main, mentions="'main'", ask=True)
        self.assertAllowed("cat > n.md <<'EOF'\ngit commit -m one\nEOF", cwd=main, ask=True)

    def test_files_that_run_without_being_named_ask(self):
        for path in ("Makefile", "justfile", ".git/hooks/pre-commit", "/etc/cron.d/x", "~/.zshrc",
                     "~/.bash_aliases", ".githooks/pre-commit", "hooks/post-merge", ".justfile",
                     "Taskfile.yml", "/etc/systemd/system/x.service", "lefthook.yml",
                     ".huskyrc.json"):
            with self.subTest(path=path):
                self.assertAsked(f"cat > {path} <<'EOF'\nx:\n\trm -rf build\nEOF", mentions="rm -rf")

    def test_what_the_hook_cannot_read_still_asks(self):
        for command in (
            "rm -rf 'unterminated",
            "echo 'it's; rm -rf build",
            "bash -c \"rm -rf build; echo it's\" 'x",
            "cat > notes.md <<'EOF'\nrm -rf build\n",
            "cat > notes.md <<'EOF' > >(sh)\nrm -rf build\nEOF",
            "tee >(sh) <<'EOF'\nrm -rf build\nEOF",
            "bash <(cat <<'EOF'\nrm -rf build\nEOF\n)",
            "case x in x) rm -rf build;; esac",
            "echo $'it\\'s'; rm -rf build",
            "echo ${x:-\"it's\"}; rm -rf build",
            "echo $((1 << 2)); rm -rf build",
            "cat > a <<EOF\nx \\\nEOF\nrm -rf build\nEOF",
        ):
            with self.subTest(command=command):
                self.assertAsked(command, mentions="rm -rf")
        self.assertAsked("git push -f 'unterminated", mentions="force-push")


class HeredocBodyTest(GitSafetyTestCase):
    def test_a_substitution_on_the_header_line_is_judged(self):
        # It runs before the body starts.
        self.assertAsked("cat > a.txt <<'EOF' && out=$(\n  git push --force\n)\nbody\nEOF",
                         mentions="force-push")

    def test_a_commit_between_two_here_documents_is_still_judged(self):
        main = make_repo(self.tmp, "main")
        seed(main)
        for command in (
            "cat > a.txt <<'EOF'\nroot = C:\\data\\\nEOF\ngit commit -m msg\n"
            "cat > b.txt <<'EOF'\nhi\nEOF",
            "cat > a.txt <<'EOF' && out=$(\n  git commit -m msg\n)\nbody\nEOF",
            "cat > a.txt <<'EOF'\r\nbody\r\nEOF\r\ngit commit -m msg\r\n"
            "cat > b.txt <<'EOF'\r\nhi\r\nEOF",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, cwd=main, mentions="'main'")
                self.assertDenied(command, cwd=main, mentions="'main'", ask=True)

    def test_code_in_a_here_document_still_blocks(self):
        for command, mentions in (
            ("bash <<'EOF'\nrm -rf build\nEOF", "rm -rf"),
            ("sh <<EOF\ngit push --force\nEOF", "force-push"),
            ("ssh host <<'EOF'\ngit reset --hard\nEOF", "git reset --hard"),
            ("cat <<'EOF' | sh\nrm -rf build\nEOF", "rm -rf"),
            ("cat > run.sh <<'EOF' | sh\nrm -rf build\nEOF", "rm -rf"),
            ("sudo tee /etc/cron.d/x <<'EOF'\nrm -rf build\nEOF", "rm -rf"),
            # A backslash at the end of a body line, or of a comment, does not join the
            # closing line to it: the commands after it are not part of a later body.
            ("cat > a.txt <<'EOF'\nroot = C:\\data\\\nEOF\nrm -rf src\ncat > b.txt <<'EOF'\nhi\nEOF",
             "rm -rf"),
            ("cat > a.txt <<'EOF'\n-v a:b \\\nEOF\ngit push --force origin main\n"
             "git commit -F - <<'EOF'\nmsg\nEOF", "force-push"),
            ("cat > a.txt <<'EOF' # note \\\nEOF\ngit reset --hard\ncat > b.txt <<'EOF'\nhi\nEOF",
             "git reset --hard"),
            # A file that is written and then run.
            ("cat > cleanup.sh <<'EOF'\nrm -rf build\nEOF\nbash cleanup.sh", "rm -rf"),
            ("cat > /tmp/x.sh <<'EOF'\ngit push -f\nEOF\nchmod +x /tmp/x.sh && /tmp/x.sh",
             "force-push"),
            ("cat > msg.txt <<'EOF'\ngit reset --hard\nEOF\ngit commit -F msg.txt; sh msg.txt",
             "git reset --hard"),
            # The shell runs a substitution in an unquoted body.
            ("cat > notes.md <<EOF\n$(git push -f)\nEOF", "force-push"),
            # The rest of the command line is read too.
            ("cat > notes.md <<'EOF' && git push -f\ntext\nEOF", "force-push"),
            ("cat > notes.md <<'EOF'\ntext\nEOF\ngit push -f", "force-push"),
            ("cat > notes.md <<'EOF'\ntext\nEOF\necho \"$(git push -f)\"", "force-push"),
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions=mentions)
                self.assertAsked(command, mentions=mentions)


class IgnoredDirectoryDeleteTest(GitSafetyTestCase):
    """`rm -rf` has no exception: a build directory its repository ignores is gated
    like anything else, from wherever the command line says it runs."""

    def test_ignored_build_directory_is_gated_like_any_other(self):
        write(self.feature, ".gitignore", "node_modules/\nbuild/\n")
        for path in ("node_modules/pkg", "build/out"):
            os.makedirs(os.path.join(self.feature, path))
        for command in (
            "rm -rf node_modules",
            "rm -fr build && ls",
            f"cd {self.feature} && rm -rf node_modules && npm ci",
            f"rm -rf {self.feature}/build",
            'docker exec app sh -c "true && rm -rf build && ls"',
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="rm -rf")
                self.assertAsked(command, mentions="rm -rf")


class AskModeTest(GitSafetyTestCase):
    """With --ask, what a user may approve asks; without it, everything denies."""

    GATED = (
        ("git push --force", "force-push"),
        ("git push -f origin main", "force-push"),
        ("git push --force-with-lease", "force-push"),
        ("git push --force-w origin main", "force-push"),
        ("git push --mirror", "mirror push"),
        ("git push origin +main", "force-push"),
        ("git send-pack --force ../remote.git main", "force-push"),
        ("git -c remote.origin.push=+main push", "force-push"),
        ("git config remote.origin.push '+refs/heads/*:refs/heads/*'", "force-push"),
        ("git config remote.origin.mirror true", "mirror push"),
        ("git remote add --mirror=push backup ../backup.git", "mirror push"),
        ("git --config-env=remote.origin.push=REFSPEC push", "force-push"),
        ("git -c alias.yolo='push --force' yolo origin main", "force-push"),
        ("git config alias.pf '!git push -f origin HEAD'", "force-push"),
        ("sh -c 'git push -f'", "force-push"),
        ('echo "$(git push -f)"', "force-push"),
        ("ssh host 'cd repo && git push --force'", "force-push"),
        ("git reset --hard HEAD~1", "git reset --hard"),
        ("git -c alias.r='reset --hard' r HEAD~1", "git reset --hard"),
        ("git clean -fd", "git clean"),
        ("truncate -s 0 app.log", "truncate"),
        ("psql -c 'DROP TABLE users'", "DROP TABLE"),
        ("ssh db \"psql app -c 'drop database prod'\"", "DROP TABLE"),
        ("rm -rf src", "rm -rf"),
        ("sudo /bin/rm -Rf /", "rm -rf"),
        ("bash -c 'rm -rf build'", "rm -rf"),
    )

    def test_gated_commands_ask_with_the_flag_and_deny_without(self):
        for command, mentions in self.GATED:
            with self.subTest(command=command):
                self.assertAsked(command, mentions=mentions)
                self.assertDenied(command, mentions=mentions)

    def test_stored_forcing_config_asks(self):
        git(self.feature, "config", "remote.backup.mirror", "true")
        self.assertAsked("git push backup", mentions="remote.backup.mirror")
        self.assertDenied("git push backup", mentions="remote.backup.mirror")
        self.assertAllowed("git push origin main", ask=True)

    def test_one_ask_lists_every_reason_once(self):
        reason = self.assertAsked(
            "git reset --hard && rm -rf src && git push -f; truncate -s 0 app.log",
            mentions=("git reset --hard", "rm -rf", "force-push", "truncate"))
        self.assertEqual(reason.count("\n- "), 4, reason)
        # The same rule reached twice is named once.
        reason = self.assertAsked("rm -rf src; rm -rf docs; bash -c 'rm -rf lib'")
        self.assertEqual(reason.count("\n- "), 1, reason)

    def test_rules_nobody_approves_in_chat_deny_with_the_flag_too(self):
        main = make_repo(self.tmp, "main")
        seed(main)
        self.assertDenied("git commit -m 'msg'", cwd=main, mentions="'main'", ask=True)
        write(self.feature, ".env", "KEY=1\n")
        self.assertDenied("git add .env", mentions=".env", ask=True)
        git(self.feature, "add", ".env")
        self.assertDenied("git commit -m 'msg'", mentions=".env", ask=True)
        for command, mentions in (
            ("mkfs.ext4 /dev/sdb1", "mkfs"),
            ("dd if=/dev/zero of=/dev/disk2", "dd"),
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions=mentions, ask=True)

    def test_an_ask_never_hides_a_deny(self):
        main = make_repo(self.tmp, "main")
        seed(main)
        write(self.feature, ".env", "KEY=1\n")
        for command, cwd, mentions in (
            ("git reset --hard && git add .env", None, ".env"),
            ("git add .env; git reset --hard", None, ".env"),
            ("rm -rf src; mkfs.ext4 /dev/sdb1", None, "mkfs"),
            ("sudo mkfs.ext4 /dev/sdb1 && rm -rf src", None, "mkfs"),
            ("git clean -fd && dd if=/dev/zero of=/dev/disk2", None, "dd"),
            ("git push -f && git commit -m 'msg'", main, "'main'"),
            ("truncate -s 0 app.log; git commit -m 'msg'", main, "'main'"),
            ("psql -c 'DROP TABLE users' && git add .env", None, ".env"),
            # The ask comes from one pass over the command line, the deny from another.
            ("bash -c 'git reset --hard'; git add .env", None, ".env"),
            ('echo "$(git push -f)"; git add .env', None, ".env"),
            ("ssh host 'rm -rf /srv/app'; sudo mkfs.ext4 /dev/sdb1", None, "mkfs"),
            ("git -c alias.r='reset --hard' r && git add .env", None, ".env"),
            ("rm -rf src\ngit add .env", None, ".env"),
        ):
            with self.subTest(command=command):
                self.assertDenied(command, cwd=cwd, mentions=mentions, ask=True)
                self.assertDenied(command, cwd=cwd)

    def test_staged_secret_denies_behind_an_ask(self):
        write(self.feature, ".env", "KEY=1\n")
        git(self.feature, "add", ".env")
        self.assertDenied("git reset --hard HEAD~1 && git commit -m 'msg'",
                          mentions=".env", ask=True)

    def test_a_crash_after_an_ask_still_asks(self):
        # Run main() with one later check broken: the ask already collected must be
        # sent, not lost to the fail-open exit.
        script = os.path.join(HOOKS_DIR, "executable_" + HOOK)
        code = (
            "import importlib.util, sys\n"
            "sys.argv = [sys.argv[1], *sys.argv[2:]]\n"
            "spec = importlib.util.spec_from_file_location('hook', sys.argv[0])\n"
            "hook = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(hook)\n"
            "def broken(*args):\n"
            "    raise RuntimeError('broken check')\n"
            "hook.check_sql_drop = broken\n"
            "hook.main()\n"
        )

        def run(command, *flags):
            res = subprocess.run(
                [sys.executable, "-B", "-c", code, script, *flags],
                input=json.dumps(bash_payload(command, self.feature)),
                capture_output=True, text=True, env={**os.environ, **GIT_ENV}, check=False)
            return HookResult(res.returncode, res.stdout, res.stderr)

        res = run("git reset --hard", "--ask")
        self.assertTrue(res.asked, res.stdout + res.stderr)
        self.assertIn("git reset --hard", res.reason)
        # Nothing asked: fail open as before, loudly.
        res = run("ls", "--ask")
        self.assertEqual((res.returncode, res.stdout), (1, ""), res.stderr)
        # Without the flag the first gated rule denies before anything can break.
        self.assertTrue(run("git reset --hard").denied)

    def test_harmless_commands_stay_silent_with_the_flag(self):
        for command in (
            "rm -r build", "rm -f build.log", "git reset --soft HEAD~1", "git clean -n",
            "git commit -m 'fix rm -rf handling'", "grep -n 'DROP TABLE' schema.sql",
            "echo 'never run rm -rf here'", "git push origin main", "git push",
            "git push --force-if-includes origin main", "bash -c 'git status'",
            "git config alias.co checkout", "git -c alias.p=push p origin main",
            'git push -u origin "$(git branch --show-current)"',
        ):
            with self.subTest(command=command):
                self.assertAllowed(command, ask=True)

    def test_malformed_envelopes_are_allowed_with_the_flag(self):
        for payload in ("", "not json", "[]", {"tool_input": {}},
                        {"tool_input": ["rm -rf /"]}):
            with self.subTest(payload=payload):
                res = run_hook(HOOK, payload, env=GIT_ENV, args=["--ask"])
                self.assertTrue(res.allowed, res.stdout + res.stderr)


class LongCommandTest(GitSafetyTestCase):
    def test_matching_stays_linear_on_long_commands(self):
        # A hook that times out lets the command through. Quadratic work on any of
        # these takes minutes, linear work a few seconds at most.
        n = 20_000
        for name, filler in (
            ("flat substitutions", '"$(a)" ' * n),
            ("nested substitutions", '"$(a ' * n + ')"' * n),
            ("unclosed substitutions", '"$(a ' * n),
            ("unclosed here-documents", "cat <<A\n" * n),
            ("here-document operators", "<<A " * n + "\n"),
            ("open parentheses", '"$(' + "(" * n),
            ("backticks", '"`a`" ' * n),
        ):
            with self.subTest(name):
                started = time.monotonic()
                res = self.hook(filler)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertLess(time.monotonic() - started, 10)


class AliasBudgetTest(GitSafetyTestCase):
    def test_aliases_that_multiply_are_denied_quickly(self):
        calls = "; ".join(["git a{n}"] * 9)
        defs = " && ".join(
            f"git config alias.a{n} '!{calls.format(n=n + 1)}'" for n in range(1, 8))
        started = time.monotonic()
        self.assertDenied(f"{defs} && git a1", mentions="too many aliases")
        self.assertLess(time.monotonic() - started, 10)


class FailOpenTest(GitSafetyTestCase):
    def test_a_crash_in_the_reader_does_not_let_a_command_through(self):
        script = os.path.join(HOOKS_DIR, "executable_" + HOOK)
        code = (
            "import importlib.util, sys\n"
            "sys.argv = sys.argv[1:]\n"
            "spec = importlib.util.spec_from_file_location('hook', sys.argv[0])\n"
            "hook = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(hook)\n"
            "def broken(*args):\n"
            "    raise RuntimeError('broken reader')\n"
            "sys.modules['_shell'].Reader.code = broken\n"
            "hook.main()\n"
        )
        res = subprocess.run(
            [sys.executable, "-B", "-c", code, script, "--ask"],
            input=json.dumps(bash_payload("ls; rm -rf build", self.feature)),
            capture_output=True, text=True, env={**os.environ, **GIT_ENV}, check=False)
        self.assertTrue(HookResult(res.returncode, res.stdout, res.stderr).asked, res.stderr)

    @unittest.skipUnless(os.path.exists("/usr/bin/python3"), "no system Python")
    def test_the_system_python_runs_the_hook(self):
        # macOS ships an older Python, which runs the hook when Homebrew's is not on PATH.
        res = subprocess.run(
            ["/usr/bin/python3", "-B", os.path.join(HOOKS_DIR, "executable_" + HOOK), "--ask"],
            input=json.dumps(bash_payload("echo \"$(ls)\"; rm -rf build", self.feature)),
            capture_output=True, text=True, env={**os.environ, **GIT_ENV}, check=False)
        self.assertTrue(HookResult(res.returncode, res.stdout, res.stderr).asked, res.stderr)

    def test_malformed_envelopes_are_allowed(self):
        for payload in ("", "not json", "[]", "null", {"tool_input": {}},
                        {"tool_input": {"command": 42}},
                        {"tool_input": "git push --force"},
                        {"tool_input": ["rm -rf /"]}):
            with self.subTest(payload=payload):
                res = run_hook(HOOK, payload, env=GIT_ENV)
                self.assertTrue(res.allowed, res.stdout + res.stderr)

    def test_unparseable_harmless_commands_are_allowed(self):
        self.assertAllowedBothWays("echo it's; git push origin main")


if __name__ == "__main__":
    unittest.main()
