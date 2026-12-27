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
        seed(self.main)  # a repository's first commit is allowed: see FirstCommitTest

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

    def test_cd_decides_which_repository_is_judged(self):
        self.assertAllowedBothWays(f"cd {self.feature} && git commit -m 'msg'", cwd=self.main)
        self.assertAllowedBothWays(f"cd {self.tmp} && git -C feat-x commit -m 'msg'", cwd=self.main)
        self.assertDenied(f"cd {self.main} && git commit -m 'msg'", mentions="'main'")
        self.assertDenied(f"cd {self.tmp} && git -C main commit -m 'msg'", mentions="'main'")
        # A directory the hook can't read is judged by where the command line starts.
        self.assertDenied('cd "$REPO" && git commit -m msg', cwd=self.main, mentions="'main'")
        # One that doesn't exist yet is judged by the repository around it.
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
    def setUp(self):
        super().setUp()
        write(self.feature, ".env", "KEY=1\n")
        git(self.feature, "add", ".env")
        git(self.feature, "commit", "-q", "-m", "a secret that should never have been here")

    def test_staged_deletion_of_a_secret_file_is_allowed(self):
        git(self.feature, "rm", "-q", "--cached", ".env")
        self.assertAllowedBothWays("git commit -m 'stop tracking .env'")

    def test_deletion_picked_up_by_commit_all_is_allowed(self):
        os.remove(os.path.join(self.feature, ".env"))
        self.assertAllowedBothWays("git commit -am 'remove .env'")

    def test_staged_change_to_a_secret_file_is_still_denied(self):
        write(self.feature, ".env", "KEY=2\n")
        self.assertDenied("git commit -am 'msg'", mentions=".env")
        git(self.feature, "add", ".env")
        self.assertDenied("git commit -m 'msg'", mentions=".env")
        self.assertDenied("git commit -m 'msg'", mentions=".env", ask=True)


class DestructiveFixesTest(GitSafetyTestCase):
    def test_truncate_and_mkfs_as_a_searched_word_are_allowed(self):
        for command in (
            "grep truncate notes.md",
            "grep -rn 'truncate' src/ | head",
            "git log --oneline | grep -i truncate",
            "rg -n mkfs docs/",
            "if grep -q mkfs.ext4 setup.sh; then echo found; fi",
            "python3 -c 'f.truncate(0)'",
        ):
            with self.subTest(command=command):
                self.assertAllowedBothWays(command)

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
            # Run by another command, which only a search for text rules out.
            "find . -name '*.log' -exec truncate -s 0 {} +",
            "docker exec app truncate -s 0 /var/log/app.log",
            "kubectl exec pod -- truncate -s 0 /var/log/app.log",
            "eval truncate -s 0 app.log",
            "grep -l ERROR *.log | xargs truncate -s 0",
            "grep -q x notes.md && truncate -s 0 notes.md",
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

    def test_git_clean_dry_run_is_allowed(self):
        for command in ("git clean -n", "git clean -nfd", "git clean -fd -n",
                        "git clean -fdx --dry-run", "git clean -n -x -f"):
            with self.subTest(command=command):
                self.assertAllowedBothWays(command)
        for command in (
            "git clean -fd", "git clean -f -x", "git clean -ffdx",
            # An `n` that is not git clean's own -n: -e's pattern, another command's option.
            "git clean -fd -e.env", "git clean -fdx -enode_modules", "git clean -fd -e notes",
            "git clean -fde nightly", "git clean -fd --exclude nightly",
            "sudo -n git clean -fdx", "nice -n 10 git clean -fd",
            "ls | xargs -n1 -I{} git -C {} clean -fdx", "git clean -fd -- -n",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="git clean")
                self.assertAsked(command, mentions="git clean")


class FileHeredocTest(GitSafetyTestCase):
    """A here-document that only writes a file is text. Any other is still code."""

    def test_text_written_to_a_file_is_allowed(self):
        for command in (
            "cat > notes.md <<'EOF'\nNever run rm -rf build here.\nrm -rf build\n"
            "git push --force\ngit reset --hard\nEOF",
            "cat >> docs/runbook.md <<EOF\ngit push --force origin main\nEOF\ngit status",
            "cat <<'EOF' > cleanup.sh\n#!/bin/sh\nrm -rf \"$1\"\nEOF\nls -l",
            # Named again only as the message file of a commit or a pull request.
            "cat > /tmp/msg.txt <<'EOF'\nStop git push --force in CI\n\nrm -rf build ran too.\nEOF\n"
            "git commit -F /tmp/msg.txt",
            "cat > body.md <<'EOF'\ngit reset --hard is gated now\nEOF\n"
            "gh pr create --title x --body-file body.md",
            "mkdir -p docs && cat > docs/x.md <<'EOF'\ntruncate -s 0 app.log\nEOF",
            "tee notes.md <<'EOF'\npsql -c 'DROP TABLE users'\nEOF",
            "cat > notes.md <<'EOF'\nIt's `git push -f` that hurts.\nEOF\ngit status",
        ):
            with self.subTest(command=command):
                self.assertAllowedBothWays(command)

    def test_code_in_a_here_document_still_blocks(self):
        for command, mentions in (
            ("bash <<'EOF'\nrm -rf build\nEOF", "rm -rf"),
            ("sh <<EOF\ngit push --force\nEOF", "force-push"),
            ("ssh host <<'EOF'\ngit reset --hard\nEOF", "git reset --hard"),
            ("cat <<'EOF' | sh\nrm -rf build\nEOF", "rm -rf"),
            ("cat > run.sh <<'EOF' | sh\nrm -rf build\nEOF", "rm -rf"),
            ("sudo tee /etc/cron.d/x <<'EOF'\nrm -rf build\nEOF", "rm -rf"),
            ("cat <<'EOF'\nrm -rf build\nEOF", "rm -rf"),
            # The file is named again, so the command line may run it.
            ("cat > cleanup.sh <<'EOF'\nrm -rf build\nEOF\nbash cleanup.sh", "rm -rf"),
            ("cat > /tmp/x.sh <<'EOF'\ngit push -f\nEOF\nchmod +x /tmp/x.sh && /tmp/x.sh",
             "force-push"),
            ("cat > msg.txt <<'EOF'\ngit reset --hard\nEOF\ngit commit -F msg.txt; sh msg.txt",
             "git reset --hard"),
            # The shell runs a substitution in an unquoted body.
            ("cat > notes.md <<EOF\n$(git push -f)\nEOF", "force-push"),
            # Only the body is dropped: the rest of the command line is still read.
            ("cat > notes.md <<'EOF' && git push -f\ntext\nEOF", "force-push"),
            ("cat > notes.md <<'EOF'\ntext\nEOF\ngit push -f", "force-push"),
            ("cat > notes.md <<'EOF'\ntext\nEOF\necho \"$(git push -f)\"", "force-push"),
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions=mentions)
                self.assertAsked(command, mentions=mentions)


class RegenerableDeleteTest(GitSafetyTestCase):
    """`rm -rf` is allowed only for a build or dependency directory, named literally,
    that its repository ignores."""

    def setUp(self):
        super().setUp()
        write(self.feature, ".gitignore", "node_modules/\nbuild/\ntarget\ndata/\n.env\n")
        for path in ("node_modules/pkg", "build/out", "data/db", "src", "dist/js",
                     "web/node_modules/pkg", "web/src"):
            os.makedirs(os.path.join(self.feature, path))
        write(self.feature, "web/.gitignore", "node_modules/\n")
        self.loose = os.path.join(self.tmp, "loose")  # not in any repository
        os.makedirs(os.path.join(self.loose, "node_modules"))

    def test_ignored_build_directories_are_allowed(self):
        for command in (
            "rm -rf node_modules",
            "rm -fr build && ls",
            "rm -r -f ./node_modules/ build",
            "rm -rf node_modules 2>/dev/null",
            "rm -rf build > /dev/null 2>&1; npm ci",
            f"cd {self.feature}/web && rm -rf node_modules && npm ci",
            f"cd {self.feature}/web\nrm -rf node_modules; npm ci | tail -3",
            "rm -rf web/node_modules",
            f"rm -rf {self.feature}/node_modules",
            f"rm -rf {self.feature}/web/../build",
        ):
            with self.subTest(command=command):
                self.assertAllowedBothWays(command)

    def test_anything_else_still_blocks(self):
        os.symlink(os.path.join(self.feature, "src"), os.path.join(self.feature, "target"))
        write(self.feature, "web/build", "a file, not a directory\n")
        for command in (
            "rm -rf src",                        # not ignored
            "rm -rf dist",                       # the name alone is not enough
            "rm -rf data",                       # ignored alone is not enough
            "rm -rf .env",
            "rm -rf node_modules src",           # every target has to pass
            "rm -rf node_module*",               # a glob
            "rm -rf {node_modules,build}",       # a brace list
            'rm -rf "$DIR/node_modules"',        # a variable
            "rm -rf ~/node_modules",
            "rm -rf $(pwd)/node_modules",
            "rm -rf target",                     # a link, to src
            "rm -rf web/build",                  # a file
            "rm -rf missing/node_modules",       # does not exist
            "rm -rf node_modules/..",            # resolves to the repository
            "rm -rf -- node_modules",
            f"rm -rf {self.loose}/node_modules",  # no repository ignores it
            f"cd {self.loose} && rm -rf node_modules",
            "sudo rm -rf node_modules",          # not the command line's own rm
            "find . -name node_modules -exec rm -rf {} +",
            "ssh host 'rm -rf node_modules'",    # another machine's path
            "ssh host rm -rf node_modules",
            "docker exec web rm -rf node_modules",
            "bash -c 'cd /srv/app && rm -rf node_modules'",
            'echo "$(rm -rf node_modules)"',
            "git -c alias.wipe='!rm -rf node_modules' wipe",
        ):
            with self.subTest(command=command):
                self.assertDenied(command, mentions="rm -rf")
                self.assertAsked(command, mentions="rm -rf")

    def test_a_line_the_hook_cannot_follow_still_blocks(self):
        os.symlink(os.path.join(self.feature, "web"), os.path.join(self.loose, "link"))
        # The delete may run somewhere other than where the hook would look.
        elsewhere = (
            f"pushd {self.feature} && popd && rm -rf node_modules",
            f"cd {self.feature} && cd - && rm -rf node_modules",
            f"(echo hi && cd {self.feature} && ls); rm -rf node_modules",
            f"cd {self.feature} || true; rm -rf node_modules",
            f"cd {self.feature} | cat; rm -rf node_modules",
            f"test -f flag && cd {self.feature}; rm -rf node_modules",
            f'echo "; cd {self.feature} ;"; rm -rf node_modules',
            f"cd {self.feature} && npm run dev &\nrm -rf node_modules",
            f"# cd {self.feature}\nrm -rf node_modules",
            "cd link && cd .. && rm -rf node_modules",
            # The shell does not expand a quoted tilde, so this cd fails.
            'cd "~/app"; rm -rf node_modules',
            'cd "~/app"\nrm -rf node_modules',
            # Two comments with apostrophes hide the second cd from a quote-aware split.
            f"cd {self.feature}\ntrue # don't\ncd {self.loose} # it's\nrm -rf node_modules",
            f"cd {self.feature} && cd {self.loose} && rm -rf node_modules",
            f"cd {self.feature}/gone/..; rm -rf node_modules",
            f"cd {self.feature} &&\n  # don't wait\n  npm ci &\nrm -rf node_modules\n# it's stale",
        )
        here = (
            # Only the one absolute cd at the head of a line is followed.
            "cd web && rm -rf node_modules",
            f"ls && cd {self.feature}/web && rm -rf node_modules",
            f'cd "{self.feature}/web" && rm -rf node_modules',
            # A line that changes branch is not followed either.
            "git checkout main && rm -rf node_modules",
            "git switch -c feat/y; rm -rf build",
            f"if true; then cd {self.loose}; rm -rf node_modules; fi",
            f"{{ cd {self.loose} && rm -rf node_modules; }}",
            f"builtin cd {self.loose} && rm -rf node_modules",
            'cd "$DIR" && rm -rf node_modules',
            "cd -P web && rm -rf node_modules",
            # A here-document's lines may be another machine's commands.
            "ssh host <<'EOF'\nrm -rf node_modules\nEOF",
            "ssh host bash -s <<'EOF'\nrm -rf build\nEOF",
            "docker exec -i app sh <<'EOF'\nrm -rf node_modules\nEOF",
        )
        for cwd, commands in ((self.loose, elsewhere), (self.feature, here)):
            for command in commands:
                with self.subTest(command=command):
                    self.assertDenied(command, cwd=cwd, mentions="rm -rf")
                    self.assertAsked(command, cwd=cwd, mentions="rm -rf")

    def test_directory_holding_a_tracked_file_still_blocks(self):
        # git does not report a directory as ignored once a file in it is tracked.
        self.assertAllowed("rm -rf build")
        write(self.feature, "build/out/keep.txt", "x\n")
        git(self.feature, "add", "-f", "build/out/keep.txt")
        self.assertDenied("rm -rf build", mentions="rm -rf")
        self.assertAsked("rm -rf build", mentions="rm -rf")
        # However the ignore rule is written, and wherever in it the file sits.
        write(self.feature, ".gitignore", "node_modules\n")
        self.assertAllowed("rm -rf node_modules")
        write(self.feature, "node_modules/pkg/patched.js", "x\n")
        git(self.feature, "add", "-f", "node_modules/pkg/patched.js")
        self.assertDenied("rm -rf node_modules", mentions="rm -rf")
        self.assertAsked("rm -rf web/../node_modules", mentions="rm -rf")

    def test_tracked_file_under_another_capitalization_still_blocks(self):
        # `dist` is on disk; the index knows its file as `Dist/kept.txt`.
        write(self.feature, ".gitignore", "dist\ntarget\n")
        write(self.feature, "dist/kept.txt", "x\n")
        git(self.feature, "add", "-f", "dist/kept.txt")
        git(self.feature, "mv", "-f", "dist/kept.txt", "Dist/kept.txt")
        # `Target` is on disk and in the index; the command names it `target`.
        write(self.feature, "Target/kept.txt", "x\n")
        git(self.feature, "add", "-f", "Target/kept.txt")
        if not os.path.isdir(os.path.join(self.feature, "target")):
            self.skipTest("the disk tells Target from target")
        for command in ("rm -rf dist", "rm -rf target"):
            self.assertDenied(command, mentions="rm -rf")
            self.assertAsked(command, mentions="rm -rf")

    def test_directory_that_is_a_repository_of_its_own_still_blocks(self):
        # The repository around it ignores `target` and tracks nothing in it, but
        # the one inside has files of its own.
        inner = make_repo(self.feature, "target")
        self.assertAllowed("rm -rf target")
        write(inner, "notes.md", "x\n")
        git(inner, "add", "notes.md")
        self.assertDenied("rm -rf target", mentions="rm -rf")
        self.assertAsked("rm -rf target", mentions="rm -rf")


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
