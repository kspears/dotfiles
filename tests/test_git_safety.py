"""Behavior tests for dot_claude/hooks/executable_git-safety.py."""
import os
import subprocess
import tempfile
import time
import unittest

from hookrun import bash_payload, run_hook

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
