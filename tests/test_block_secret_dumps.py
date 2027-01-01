"""Behavior tests for dot_claude/hooks/executable_block-secret-dumps.py."""
import json
import os
import subprocess
import sys
import time
import unittest

from hookrun import HOOKS_DIR, HookResult, bash_payload, run_hook

HOOK = "block-secret-dumps.py"
PREFIX = "blocked by secret-dump filter: "

DENIED = [
    ("systemctl show nginx", "systemctl show"),
    ("SYSTEMCTL SHOW nginx", "systemctl show"),
    ("sudo systemctl show --property=Environment app", "systemctl show"),
    ("cat /proc/1234/environ", "/proc/<pid>/environ"),
    ("tr '\\0' '\\n' < /proc/1/environ", "/proc/<pid>/environ"),
    ("cat /proc/self/environ", "/proc/<pid>/environ"),
    ("cat /proc/thread-self/environ", "/proc/<pid>/environ"),
    ("cat /proc/$$/environ", "/proc/<pid>/environ"),
    ("xargs -0 < /proc/$(pgrep app)/environ", "/proc/<pid>/environ"),
    ("cat /proc/1/task/1/environ", "/proc/<pid>/environ"),
    ("cat /proc/self/'environ'", "/proc/<pid>/environ"),
    ("cat /proc/self/\\environ", "/proc/<pid>/environ"),
    ("cat /proc/self/env\"iron\"", "/proc/<pid>/environ"),
    ("ansible-vault view group_vars/all/vault.yml", "ansible-vault view"),
    ("kubectl get secret db-creds -o yaml", "kubectl get secret"),
    ("kubectl get secrets -n prod -o json", "kubectl get secret"),
    ("kubectl get secret db-creds -ojson", "kubectl get secret"),
    ("kubectl get secret db-creds -oyaml", "kubectl get secret"),
    ("kubectl get secret db-creds -o=json", "kubectl get secret"),
    ("kubectl get secret db-creds --output yaml", "kubectl get secret"),
    ("kubectl get secret db-creds --output=json", "kubectl get secret"),
    ("kubectl get secret db-creds -o 'json'", "kubectl get secret"),
    ('kubectl get secret db-creds --output="yaml"', "kubectl get secret"),
    ("kubectl get secret db-creds -o j'son'", "kubectl get secret"),
    ("kubectl get secret db-creds \\\n  -n prod -o yaml", "kubectl get secret"),
    # Flags and the resource in any order around `get`.
    ("kubectl -n prod get secret db-creds -o yaml", "kubectl get secret"),
    ("kubectl --context c get secrets -o json", "kubectl get secret"),
    ("kubectl --namespace=prod get secrets --output=yaml", "kubectl get secret"),
    ("kubectl get -o json secret db-creds", "kubectl get secret"),
    ("kubectl get -n prod -oyaml secrets", "kubectl get secret"),
    ("kubectl -n prod get -o 'json' secret db-creds", "kubectl get secret"),
    ("kubectl get secret/db-creds -o yaml", "kubectl get secret"),
    ("kubectl get configmaps,secrets -o yaml", "kubectl get secret"),
    ("sudo /usr/local/bin/kubectl get -o=json secrets", "kubectl get secret"),
    # Every namespace, and -o in a cluster of shorthands.
    ("kubectl get secrets -A -o yaml", "kubectl get secret"),
    ("kubectl get secrets --all-namespaces -o yaml", "kubectl get secret"),
    ("kubectl get secrets -Ao yaml", "kubectl get secret"),
    ("kubectl get secrets -Aojson", "kubectl get secret"),
    ("kubectl get secret -Ao=yaml", "kubectl get secret"),
    ("kubectl get -Ao json secrets", "kubectl get secret"),
    ("kubectl get secrets -An prod -o yaml", "kubectl get secret"),
    ("ps e", "`ps e`"),
    ("ps eww", "`ps e`"),
    ("ps auxe", "`ps e`"),
    ("ps auxwwe | grep app", "`ps e`"),
    ("ps -E", "`ps e`"),
    ("ps -axE", "`ps e`"),
    ("ps aux -E", "`ps e`"),
    ("ps -p 1 e", "`ps e`"),
    ("ps -o pid,command -E", "`ps e`"),
    ("sudo ps 'eww'", "`ps e`"),
    ("ssh web1 'ps eww'", "`ps e`"),
    ("ssh web1 ps eww", "`ps e`"),
    ("bash -c 'ps eww'", "`ps e`"),
    ("echo $(ps eww)", "`ps e`"),
    ("(ps eww)", "`ps e`"),
    ("x=`ps e`", "`ps e`"),
    ("ps --forest e", "`ps e`"),
    ("ps 2>&1 eww", "`ps e`"),
    ("ps >/tmp/o e", "`ps e`"),
    ("echo https://x/#a; ps eww", "`ps e`"),
    ("watch -n 5 ps e", "`ps e`"),
    # macOS: -C is a flag there, so -E after it still prints environments.
    ("ps -CE", "`ps e`"),
    ("ps -CaE", "`ps e`"),
    # ps run inside a container.
    ("docker exec web ps eww", "`ps e`"),
    ("docker exec -it web ps e", "`ps e`"),
    ("docker exec -e FOO=1 -u root -w /app web ps auxe", "`ps e`"),
    ("docker exec web ps -E", "`ps e`"),
    ("docker compose exec web ps eww", "`ps e`"),
    ("podman exec web ps eww", "`ps e`"),
    ("sudo docker exec web ps eww", "`ps e`"),
    ("ssh host docker exec web ps eww", "`ps e`"),
    ("kubectl exec pod -- ps eww", "`ps e`"),
    ("kubectl exec -it pod -c app -- ps eww", "`ps e`"),
    ("kubectl -n prod exec pod -- ps e", "`ps e`"),
    ("docker container exec web ps eww", "`ps e`"),
    ("podman container exec web ps e", "`ps e`"),
    ("docker exec -itu root web ps e", "`ps e`"),
    ("docker exec web sudo ps eww", "`ps e`"),
    ("docker -l debug exec web ps e", "`ps e`"),
    ("docker compose --ansi never exec web ps e", "`ps e`"),
    ("kubectl --cluster prod exec pod -- ps eww", "`ps e`"),
    ("kubectl exec pod -c app ps e", "`ps e`"),
    ("docker compose --progress plain exec web ps e", "`ps e`"),
    ("container exec web ps eww", "`ps e`"),
    ("crictl exec -it abc123 ps e", "`ps e`"),
    ("lxc exec c1 -- ps eww", "`ps e`"),
    ("crictl -r unix:///run/c.sock exec abc123 ps e", "`ps e`"),
    ("docker exec a docker exec b ps e", "`ps e`"),
    ("ps -Cu e", "`ps e`"),
    ("incus exec c1 --user 0 -- ps e", "`ps e`"),
    # kubectl's other subcommands don't hide a wrapped ps.
    ("sudo kubectl debug pod -it --image=busybox -- ps e", "`ps e`"),
    ("ssh host kubectl run t --rm -it --image=busybox -- ps e", "`ps e`"),
    ("kubectl get -n x secret 2>/dev/null -o yaml", "kubectl get secret"),
    ('echo "$(ps eww)"', "`ps e`"),
    ('OUT="`ps auxe`"', "`ps e`"),
    ("echo $(kubectl -n prod get secret db -o yaml)", "kubectl get secret"),
    ("(kubectl -n prod get secret db -o yaml)", "kubectl get secret"),
    # environ written out; spellings that hide the name are out of scope (see the
    # hook's docstring), so they are not listed here.
    ("cat /proc/self/{status,limits,environ}", "/proc/<pid>/environ"),
    ("cat /p*/self/environ", "/proc/<pid>/environ"),
    ("cd / && cat proc/self/environ", "/proc/<pid>/environ"),
    ("cat /proc/*/environ", "/proc/<pid>/environ"),
    ("cd /proc/self && cat environ", "/proc/<pid>/environ"),
    ("f=environ; cat /proc/self/$f", "/proc/<pid>/environ"),
    ("cat /proc/$(" + "x" * 300 + ")/environ", "/proc/<pid>/environ"),
    ("op read op://vault/item/password", "op read"),
    ("op item get 'GitHub Token' --fields credential", "op read"),
    ("op-agent read op://Agents/item/credential", "op read"),
    ("~/.local/bin/op-agent item get cloudflare --fields credential", "op read"),
    ("security find-generic-password -a me -s op-service-account -w", "service account"),
    ("t=$(security find-generic-password -ws op-service-account)", "service account"),
    ("security find-generic-password -g -s op-service-account", "service account"),
    ("ssh web1 printenv", "printenv"),
    ("ssh -p 2222 web1 env", "printenv"),
    ("ssh web1 'env | sort'", "printenv"),
    # Files that hold secrets, printed by name.
    ("cat .env", "holds secrets"),
    ("cat ./app/.env.local", "holds secrets"),
    ("head -n 5 /srv/app/.env.production", "holds secrets"),
    ("sudo cat /etc/app/.env", "holds secrets"),
    ("grep API .env", "holds secrets"),
    ("rg -n TOKEN config/.env.staging", "holds secrets"),
    ("cat .env | sort", "holds secrets"),
    ("bash -c 'cat .env'", "holds secrets"),
    ("cat '.env'", "holds secrets"),
    ("cat < .env", "holds secrets"),
    ("sort <.env.local", "holds secrets"),
    ("cat ~/.ssh/id_ed25519", "holds secrets"),
    ("less ~/.ssh/id_rsa", "holds secrets"),
    ("cat certs/server.key", "holds secrets"),
    ("base64 tls/private.pem", "holds secrets"),
    ("cat ~/.netrc", "holds secrets"),
    ("cat ~/.aws/credentials", "holds secrets"),
    ("tail credentials.json", "holds secrets"),
    ("diff .env .env.example", "holds secrets"),
    ("grep -e API .env", "holds secrets"),
    ("grep -o '^API_[A-Z_]*=.*' .env", "holds secrets"),
    ("grep -n PROXMOX ~/code/app/.env", "holds secrets"),
    ('cat < "./.env"', "holds secrets"),
    # Letters that are quiet in one tool and print the file in another.
    ("diff -c .env .env.example", "holds secrets"),
    ("diff -l .env .env.example", "holds secrets"),
    ("rg -L TOKEN .env", "holds secrets"),
    # After a reserved word, and the other plain readers.
    ("if [ -f .env ]; then cat .env; fi", "holds secrets"),
    ("for f in a; do head .env; done", "holds secrets"),
    ("{ cat .env; }", "holds secrets"),
    ("! cat .env.local", "holds secrets"),
    ("sed -n '1,20p' .env", "holds secrets"),
    ("sed -e p .env", "holds secrets"),
    ("jq . credentials.json", "holds secrets"),
    ("paste .env", "holds secrets"),
    ("grep -eTOKEN .env", "holds secrets"),
    ("cat .dev.vars", "holds secrets"),
    ("cat config/.env.production.local", "holds secrets"),
    ("cat .env.bak", "holds secrets"),
    ("cat .env.ci", "holds secrets"),
    ("cat .dev.vars.staging", "holds secrets"),
    ("time -p cat .env", "holds secrets"),
    ("if time -p cat .env; then :; fi", "holds secrets"),
]

ALLOWED = [
    "systemctl status --no-pager -n 0 nginx",
    "systemctl is-active nginx",
    "ps aux | grep nginx",
    "ansible-vault edit group_vars/all/vault.yml",
    "ansible-vault encrypt vault.yml",
    "kubectl get secret db-creds",
    "kubectl get pods -o yaml",
    "kubectl get pods -o json",
    "kubectl get secret db-creds -o jsonpath='{.metadata.name}'",
    "cat /etc/hosts",
    "cat /proc/cpuinfo /etc/environment",
    "kubectl get secret db-creds -o name",
    "kubectl get secrets -o wide",
    "ls /proc/self/fd",
    "kubectl -n prod get pods -o json",
    "kubectl get -o json pods",
    "kubectl --context c get secrets",
    "kubectl -n prod get secret db-creds -o jsonpath='{.metadata.name}'",
    "kubectl get configmap my-secret-config -o yaml",
    "kubectl describe secret db-creds",
    "kubectl get pods -o json; kubectl get secrets",
    "ps aux",
    "ps -ef",
    "ps -A",
    "ps -eo pid,etime,command",
    "ps -o user,pid -p 1",
    "ps -U kevin",
    "ps axo pid,user,etime",
    "ps aux --sort=-%mem",
    "ps -ax | grep e",
    "pgrep -fl sleep",
    "docker ps -a",
    "cat /proc/cpuinfo",
    "cat /proc/self/status",
    "cat /proc/self/{status,limits}",
    "ls /proc/*/status",
    "cat /proc/meminfo; python3 -c 'import os; print(os.getpid())'",
    "python3 -c 'import os; print(os.environ[\"HOME\"])'",
    "python3 -c 'import os; print(os.environ[\"HOME\"])'; cat /proc/cpuinfo",
    "grep -rn \"os.environ\" src/processors/",
    "grep -rn environ ~/code/app/process/",
    "ls -d /proc/[0-9]*",
    "cat /proc/cpuinfo; curl https://example.com/search?" + "q" * 400,
    "docker compose ps web",
    "docker compose ps jellyfin",
    "\\docker compose ps web",
    "cat /proc/$(pgrep app)/status",
    "docker compose -f prod.yml ps web",
    "docker-compose -p proj ps web",
    "grep ps e",
    "apropos ps env",
    "grep -rn 'ps e' sh",
    "cat src/environ.py",
    "vim lib/environ.ts",
    "git commit -m \"Fix ps output in the exporter\"",
    "gh pr create --title \"Bump ps version\"",
    "echo \"the ps are here\"",
    # Substitutions in double quotes run; single-quoted text and comments don't.
    "echo '$(ps eww)'",
    "echo '\"$(ps eww)\"'",
    "echo \"\\$(ps eww)\"",
    "echo \"$(ps aux | grep app)\"",
    "git commit -m \"$(cat <<'EOF'\nDon't run `ps eww` here\nEOF\n)\"",
    "kubectl -n secrets get pods -o yaml",
    "kubectl get pods -n secret -o json",
    "kubectl get pods -o json && echo secret",
    "kubectl get secrets -A",
    "kubectl get secrets -An prod",
    "kubectl get secrets -Ao wide",
    "kubectl get pods -Ao yaml",
    "kubectl get secrets -Ao jsonpath='{.items[*].metadata.name}'",
    "ps -C sleep",
    "ps -Csleep",
    "ps -g staff",
    "ps -gE",
    "ps -Ce",
    "docker exec web ps aux",
    "docker exec web grep ps e",
    "docker exec -it web sh",
    "kubectl exec pod -- grep ps e",
    "kubectl exec -it pod -- ps aux",
    "lxc exec c1 -- ps aux",
    "container ls",
    "crictl ps -a",
    "docker logs web | grep 'ps e'",
    "op item list",
    "op signin",
    "op-agent vault list",
    "op-agent run --env-file=.env -- make plan",
    "security find-generic-password -a me -s op-service-account",
    "security find-generic-password -s other-item -w",
    "printenv PATH",
    "env | grep PATH",
    "ssh web1 uptime",
    "ssh web1 env FOO=bar ./run.sh",
    # A bare glob is not a /proc read.
    "ls *",
    "git add *",
    "rm build/*",
    "find . -name '*.eml'",
    "ls -la src/* | head",
    "cat /proc/cpuinfo; ls *",
    "cat > v_test.go <<'EOF'\nfunc TestX(t *testing.T) { _ = a * b }\nEOF",
    # Templates, reads that do not print the values, and other names.
    "cat .env.example",
    "cat app/.env.sample",
    "head .env.local.template",
    "cut -d= -f1 .env",
    "sed -i '' 's/^DEBUG=.*/DEBUG=1/' .env",
    "ls -la .env",
    "test -f .env && echo present",
    "cp .env.example .env",
    "cat ~/.ssh/id_ed25519.pub",
    "cat README.env.md",
    "cat .envrc",
    "cat src/environment.ts",
    "cat < input.txt",
    "cat <<EOF > notes.txt\nsee .env.example\nEOF",
    "cat dot_claude/hooks/executable_block-secret-dumps.py",
    # A searcher's pattern, and options that print no line of the file.
    "git ls-files | grep -x .env",
    "grep -rIn 'routehook\\|routing.key' src",
    "grep -c PROXMOX .env",
    "grep -q '^API_KEY=' .env && echo set",
    "rg -l TOKEN .env",
    "diff -q .env .env.example",
    "diff --brief .env .env.example",
    "sed -i.bak 's/^A=.*/A=1/' .env",
    "sed --in-place 's/^A=.*/A=1/' .env",
    "jq '.env' package.json",
    "if [ -f .env ]; then echo present; fi",
    "cat .env.EXAMPLE",
    "cat .dev.vars.example",
    "cat .env.tpl",
    "head .env.defaults",
    "rg --files .env.bak",
    "grep --files-with-matches TOKEN src",
    "python3 - <<'EOF'\nfiles = [x < \".env.local\", y]\nEOF",
]


class BlockSecretDumpsTest(unittest.TestCase):
    def test_secret_dumping_commands_are_denied(self):
        for command, mentions in DENIED:
            with self.subTest(command=command):
                res = run_hook(HOOK, bash_payload(command))
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertTrue(res.denied, f"expected deny, got {res.stdout!r}")
                self.assertTrue(res.reason.startswith(PREFIX), res.reason)
                self.assertIn(mentions, res.reason)

    def test_safe_commands_are_allowed(self):
        for command in ALLOWED:
            with self.subTest(command=command):
                res = run_hook(HOOK, bash_payload(command))
                self.assertTrue(res.allowed, res.stdout + res.stderr)

    def test_deeply_nested_execs_finish_cleanly(self):
        # Not a plain form, so either verdict is fine, but the hook must not crash.
        for command in ("docker exec web " * 1000 + "ps e",
                        "ssh h " + "kubectl exec pod -- " * 20000 + "uptime"):
            with self.subTest(command=command[:40]):
                res = run_hook(HOOK, bash_payload(command))
                self.assertEqual(res.returncode, 0, res.stderr[-300:])

    def test_reads_of_secret_files_are_denied(self):
        for tool, key, path in (("Read", "file_path", "/app/.env.bak"),
                                ("Read", "file_path", "/app/.env"),
                                ("Read", "file_path", "/home/u/.ssh/id_ed25519"),
                                ("Grep", "path", "/app/.env.ci"),
                                ("Grep", "path", "config/.dev.vars"),
                                ("Grep", "glob", ".env.bak")):
            with self.subTest(tool=tool, path=path):
                res = run_hook(HOOK, {"hook_event_name": "PreToolUse", "tool_name": tool,
                                      "tool_input": {key: path, "pattern": "X"}})
                self.assertTrue(res.denied, res.stdout + res.stderr)
                self.assertIn("holds secrets", res.reason)
        for tool, key, path in (("Read", "file_path", "/app/.env.example"),
                                ("Read", "file_path", "/app/.env.tpl"),
                                ("Read", "file_path", "/app/settings.py"),
                                ("Grep", "path", "/app/src"),
                                ("Grep", "glob", "*.py"),
                                ("Grep", "path", None)):
            with self.subTest(tool=tool, path=path):
                res = run_hook(HOOK, {"hook_event_name": "PreToolUse", "tool_name": tool,
                                      "tool_input": {key: path, "pattern": "X"}})
                self.assertTrue(res.allowed, res.stdout + res.stderr)

    def test_long_commands_finish_quickly(self):
        # Each matcher must stay linear: a hook that times out lets the command through.
        for label, command in (("redirects", "cat " + "< x " * 100000),
                               ("names", "cat " + "a/.env.example " * 40000),
                               ("hints", ".key" * 100000)):
            with self.subTest(label):
                start = time.monotonic()
                res = run_hook(HOOK, bash_payload(command))
                self.assertLess(time.monotonic() - start, 5)
                self.assertEqual(res.returncode, 0, res.stderr[-300:])

    def test_one_long_word_is_split_in_linear_time(self):
        # shlex alone copies a word once per character it adds: at this size, about
        # half a minute for each of the hook's two splits. Linear work takes well under
        # a second.
        start = time.monotonic()
        res = run_hook(HOOK, bash_payload(".key" * 400000))
        self.assertLess(time.monotonic() - start, 5)
        self.assertTrue(res.allowed, res.stderr[-300:])

    def test_a_long_word_is_read_like_a_short_one(self):
        # A run of 256 or more ordinary characters goes through the word splitter as
        # one stand-in character; the decision must still come from the word itself.
        run = "d/" * 200
        for command, denied in (
            (f"cat {run}.env", True),
            (f"cat {run}.env.example", False),
            (f"cat '{run}server.pem'", True),
            (f"cat {run}notes.txt {run}tls.key", True),
            (f"cat {run}notes.txt", False),
            (f"bash -c 'cat {run}id_rsa'", True),
            (f'echo "$(cat {run}.netrc)"', True),
            (f"cat {run}\\.env", True),
            (f"grep -c TOKEN {run}.env", False),
            (f"{run}.env", False),
            (f"cat {run}proc/self/env\"iron\"", True),
            (f"kubectl get {run} secret/db -o 'json'", True),
            (f"kubectl get {run} pods -o 'json'", False),
            ("cat d\0/.env", True),  # the stand-in character itself, in a short word
            ("cat d\0/.env.example", False),
            (f"cat {run}\0{run}.env", True),
        ):
            with self.subTest(command=command[:20] + "..." + command[-30:]):
                res = run_hook(HOOK, bash_payload(command))
                self.assertTrue(res.denied if denied else res.allowed,
                                res.stdout + res.stderr[-300:])

    def test_malformed_envelopes_are_allowed(self):
        for payload in ("", "not json", "[]", {"tool_input": None},
                        {"tool_input": {"command": ["systemctl", "show"]}},
                        {"tool_input": "systemctl show nginx"},
                        {"tool_input": ["systemctl show nginx"]}):
            with self.subTest(payload=payload):
                res = run_hook(HOOK, payload)
                self.assertTrue(res.allowed, res.stdout + res.stderr)


# A here-document's body is read as commands unless it is clear that it is only text
# (see STORED).
HEREDOC_BODIES = [
    # A multi-line substitution on the header line runs before the body starts.
    ("cat > a.txt <<'EOF' && out=$(\n  systemctl show nginx\n)\nbody\nEOF", "systemctl show"),
    ("bash <<'EOF'\nsystemctl show nginx\nEOF", "systemctl show"),
    ("ssh web1 <<'EOF'\ncat /proc/1/environ\nEOF", "/proc/<pid>/environ"),
    ("cat <<'EOF' | sh\nansible-vault view vault.yml\nEOF", "ansible-vault view"),
    ("sudo tee /etc/cron.d/x <<'EOF'\nop read op://vault/item/field\nEOF", "op read"),
    ("cat > notes.md <<EOF\n$(op read op://vault/item/field)\nEOF", "op read"),
    ("cat > notes.md <<'EOF'\ntext\nEOF\nsystemctl show nginx", "systemctl show"),
    ("cat > notes.md <<'EOF' && cat .env\ntext\nEOF", "holds secrets"),
    ("cat > copy.txt <<'EOF' < .env\ntext\nEOF", "holds secrets"),
    # A backslash at the end of a body line, or of a comment, does not join the
    # closing line to it: the commands after it are not part of a later body.
    ("cat > a.txt <<'EOF'\nroot = C:\\data\\\nEOF\nsystemctl show nginx\n"
     "cat > b.txt <<'EOF'\nhi\nEOF", "systemctl show"),
    ("cat > a.txt <<'EOF'\nroot = C:\\data\\\nEOF\ncat .env\ncat > b.txt <<'EOF'\nhi\nEOF",
     "holds secrets"),
    ("cat > a.txt <<'EOF' # note \\\nEOF\ncat .env\ncat > b.txt <<'EOF'\nhi\nEOF",
     "holds secrets"),
    # A file that is written and then run.
    ("cat > dump.sh <<'EOF'\nsystemctl show nginx\nEOF\nbash dump.sh", "systemctl show"),
    ("cat > /tmp/d.sh <<'EOF'\ncat /proc/1/environ\nEOF\nchmod +x /tmp/d.sh; /tmp/d.sh",
     "/proc/<pid>/environ"),
    ("cat > msg.txt <<'EOF'\nansible-vault view vault.yml\nEOF\n"
     "git commit -F msg.txt && sh msg.txt", "ansible-vault view"),
]

# Searches and commits whose line holds a dump, or may hold one, outside the pattern
# and the message.
PATTERNS_AND_MESSAGES = [
    ("if grep -q 'systemctl show' deploy.sh; then echo found; fi", "systemctl show"),
    # A quote in a comment or a here-document body hides nothing that follows it.
    ("# config check (grep doesn't show it)\nsystemctl show nginx\n# that's all", "systemctl show"),
    ("cat > n.md <<'EOF'\ngrep doesn't help\nEOF\nsystemctl show nginx\n# it's done", "systemctl show"),
    ("# note; git commit -m 'wip\nsystemctl show nginx\n# that's all", "systemctl show"),
    ("grep 'it's' notes.md; systemctl show nginx", "systemctl show"),
    ("git commit -m 'isn't; systemctl show nginx", "systemctl show"),
    # After `--` the first word is the pattern, so the next one is the file.
    ("grep -- -x /proc/self/environ", "/proc/<pid>/environ"),
    # A sed script or jq filter can name a file to read, so it is not a pattern.
    ("sed -n '1r /proc/self/environ' notes.txt", "/proc/<pid>/environ"),
    ("jq '.[] | select(.cmd == \"systemctl show\")' log.json", "systemctl show"),
    ("grep -rn foo docs/; systemctl show nginx", "systemctl show"),
    ("grep PATTERN /proc/1/environ", "/proc/<pid>/environ"),
    ("grep -r '' /proc/1/environ", "/proc/<pid>/environ"),
    ("grep -f patterns.txt /proc/self/environ", "/proc/<pid>/environ"),
    ("grep -e KEY /proc/self/environ", "/proc/<pid>/environ"),
    ("sed -n p /proc/1/environ", "/proc/<pid>/environ"),
    ("grep \"$(op read op://vault/item/field)\" notes.md", "op read"),
    ("grep \"`op read op://vault/item/field`\" notes.md", "op read"),
    ("grep foo <(systemctl show nginx)", "systemctl show"),
    ("grep foo notes.md && op read op://vault/item/field", "op read"),
    ("grep foo notes.md | ssh web1 env", "printenv"),
    ("echo 'systemctl show nginx' | sh", "systemctl show"),
    ("ssh web1 \"grep foo notes.md; systemctl show nginx\"", "systemctl show"),
    ("git commit -m \"$(systemctl show nginx)\"", "systemctl show"),
    ("git commit -m \"`op read op://vault/item/field`\"", "op read"),
    # The shell runs what an unquoted here-document holds.
    ("git commit -m \"$(cat <<EOF\nkey $(op read op://vault/item/field)\nEOF\n)\"",
     "op read"),
    ("git commit -m msg && systemctl show nginx", "systemctl show"),
    ("git commit -m 'msg'; ssh web1 env", "printenv"),
    ("git commit -F /proc/self/environ", "/proc/<pid>/environ"),
    ("git log -m 'x' && ansible-vault view vault.yml", "ansible-vault view"),
    ("echo commit -m; systemctl show nginx", "systemctl show"),
]

# The env-over-ssh rule matches `ssh` and `env` anywhere in one command, inside a longer
# word too. That is what catches a secret file printed through a program the reader
# rule does not look past, so the harmless lines it also blocks stay blocked.
SSH_LINES_NAMING_ENV = [
    "ssh web1 'docker exec app cat /app/.env'",
    "ssh web1 \"docker compose exec app cat .env\"",
    "ssh web1 'kubectl exec pod -- cat /app/.env'",
    "ssh web1 'find /srv -name .env -exec cat {} +'",
    "ssh web1 'cut -d= -f2 /srv/app/.env'",
    "ssh web1 \"awk 1 /srv/app/.env\"",
    "ssh web1 'cat /srv/app/.env'  # don't commit this",
    "# check the app's config\nssh web1 'cat /srv/app/.env'",
    "ssh web1 cat /srv/app/prod.env",
    "ssh web1 cat /etc/default/app-env",
    "ssh web1 env",
    "ssh web1 /usr/bin/env",
    "ssh web1 \"env\"",
    "ssh web1 env > remote-env.txt",
    "ssh web1 'sudo printenv DB_PASSWORD'",
    "ssh -i ~/.ssh/id_ed25519.pub web1 env",
    # Harmless, and blocked all the same.
    "ssh web1 docker compose --env-file prod.env up -d",
    "ssh web1 env python3 /opt/app/run.py",
    "ssh web1 'test -f /opt/app/env.sh && echo yes'",
    "ssh web1 'chmod 600 /opt/app/.env'",
]

# Each false positive the filter no longer makes, with the plain dumps next to it that
# must still be denied: (allowed commands, [(denied command, mentions)]).
FIXED_FALSE_POSITIVES = {
    "systemctl show naming the properties it prints": (
        [
            "systemctl show -p ActiveState nginx",
            "systemctl show nginx --property=ActiveState,SubState",
            "systemctl show -P MainPID nginx",
            "sudo systemctl show nginx -p LoadState -p UnitFileState",
            "systemctl show --property MainPID nginx | cut -d= -f2",
            "ssh web1 'systemctl show -p ActiveState --value nginx'",
            "ssh web1 'systemctl show -p ActiveState nginx; uptime'",
            "systemctl show -p ActiveState 'nginx.service'",
            "systemctl show -p ActiveState nginx 2>&1",
            "systemctl show -p Id \"$(hostname)\"",
            "systemctl show -p ActiveState nginx\ngrep Environment notes.md",
            "systemctl show --no-pager -pActiveState \\\n  -p SubState nginx 2>/dev/null",
            "# don't restart\nsystemctl show -p ActiveState 'web'",
            "systemctl show -p ActiveState nginx  # narrow",
            "systemctl show -p ActiveState 'my #unit'",
            "ssh web1 \"systemctl show -p ActiveState 'nginx.service'\" -p 2222",
        ],
        [
            ("systemctl show -p Environment nginx", "systemctl show"),
            ("systemctl show -P Environment nginx", "systemctl show"),
            ("systemctl show -pEnvironment nginx", "systemctl show"),
            ("systemctl show -p ActiveState,Environment nginx", "systemctl show"),
            ("systemctl show nginx -p ActiveState -p EnvironmentFiles", "systemctl show"),
            ("systemctl show --property=environment nginx", "systemctl show"),
            ("systemctl show -p SetCredential nginx", "systemctl show"),
            ("systemctl show -p \"\" nginx", "systemctl show"),
            ("systemctl show -p '' nginx", "systemctl show"),
            ("systemctl show -p \"$PROP\" nginx", "systemctl show"),
            ("systemctl show nginx -p ActiveState -p \"$PROP\"", "systemctl show"),
            ("ssh web1 'systemctl show nginx -p ActiveState -p \"Environment\"'",
             "systemctl show"),
            # Quotes inside the command only wrap its words; the list goes on after them.
            ("ssh web1 \"systemctl show -p ActiveState 'nginx' -p Environment\"",
             "systemctl show"),
            ("ssh web1 'systemctl show -p ActiveState \"nginx\" -p Environment'",
             "systemctl show"),
            ("systemctl show -p ActiveState 'nginx' -p Environment", "systemctl show"),
            # An apostrophe in a comment before it throws the quote tracking off.
            ("# don't restart\nsystemctl show -p ActiveState 'web' -p Environment",
             "systemctl show"),
            # An option the hook does not know may name a property: clustered, shortened.
            ("systemctl show -p ActiveState -ap Environment web", "systemctl show"),
            ("systemctl show -p ActiveState --prop Environment web", "systemctl show"),
            ("systemctl show -p ActiveState --prop=Environment web", "systemctl show"),
            # The list goes on after a redirection and over a line continuation.
            ("systemctl show -p ActiveState 2>&1 -p Environment web", "systemctl show"),
            ("systemctl show -p ActiveState &>/dev/null -p Environment web", "systemctl show"),
            ("systemctl show -p ActiveState web \\\n  -p Environment", "systemctl show"),
            ("systemctl show web -pEnvironment", "systemctl show"),
            # The words stop at a substitution or a `;` in a quoted name; a selector
            # after it is still on the line.
            ("systemctl show -p ActiveState $(hostname) -p Environment", "systemctl show"),
            ("systemctl show -p ActiveState \"$(hostname)\" -p Environment", "systemctl show"),
            ("systemctl show -p ActiveState `hostname` -p Environment", "systemctl show"),
            ("systemctl show -p ActiveState 'a;b' -p Environment", "systemctl show"),
            ("systemctl show -p ActiveState $(hostname) \\\n  -p Environment", "systemctl show"),
            ("systemctl show -p ActiveState a; systemctl show b", "systemctl show"),
            ("systemctl show -p Id a $(systemctl show b)", "systemctl show"),
            ("systemctl show -p Id a <(systemctl show b)", "systemctl show"),
            ("systemctl show -p ActiveState a && ssh web1 'systemctl show b'", "systemctl show"),
            # A comment's words are no options, and a `#` inside a word starts none.
            ("systemctl show nginx  # use -p ActiveState to narrow", "systemctl show"),
            ("systemctl show nginx # -p ActiveState", "systemctl show"),
            ("systemctl show nginx\t# -p ActiveState", "systemctl show"),
            ("systemctl show -p ActiveState nginx '#' -p Environment", "systemctl show"),
            ("systemctl show -p ActiveState 'a #b' -p Environment", "systemctl show"),
            ("systemctl show -p ActiveState nginx#1 -p Environment", "systemctl show"),
            # A -p that belongs to another command says nothing about this one.
            ("ssh web1 'systemctl show nginx' -p 2222", "systemctl show"),
            ("echo \"$(systemctl show nginx)\" -p x", "systemctl show"),
            ("systemctl show nginx | grep -p ActiveState", "systemctl show"),
        ],
    ),
}


class TextRulesTest(unittest.TestCase):
    def test_a_fixed_false_positive_is_allowed_and_the_dump_next_to_it_is_denied(self):
        for kind, (allowed, denied) in FIXED_FALSE_POSITIVES.items():
            for command in allowed:
                with self.subTest(kind=kind, command=command):
                    res = run_hook(HOOK, bash_payload(command))
                    self.assertTrue(res.allowed, res.stdout + res.stderr)
            for command, mentions in denied:
                with self.subTest(kind=kind, command=command):
                    res = run_hook(HOOK, bash_payload(command))
                    self.assertTrue(res.denied, f"expected deny, got {res.stdout!r}{res.stderr}")
                    self.assertTrue(res.reason.startswith(PREFIX), res.reason)
                    self.assertIn(mentions, res.reason)

    def test_a_here_document_body_that_may_run_is_read(self):
        for command, mentions in HEREDOC_BODIES:
            with self.subTest(command=command):
                res = run_hook(HOOK, bash_payload(command))
                self.assertTrue(res.denied, f"expected deny, got {res.stdout!r}{res.stderr}")
                self.assertIn(mentions, res.reason)

    def test_a_dump_next_to_a_pattern_or_message_is_denied(self):
        for command, mentions in PATTERNS_AND_MESSAGES:
            with self.subTest(command=command):
                res = run_hook(HOOK, bash_payload(command))
                self.assertTrue(res.denied, f"expected deny, got {res.stdout!r}{res.stderr}")
                self.assertIn(mentions, res.reason)

    def test_an_ssh_line_that_names_env_is_denied(self):
        for command in SSH_LINES_NAMING_ENV:
            with self.subTest(command=command):
                res = run_hook(HOOK, bash_payload(command))
                self.assertTrue(res.denied, f"expected deny, got {res.stdout!r}{res.stderr}")
                self.assertIn("printenv", res.reason)

    def test_text_rules_stay_linear_on_long_commands(self):
        for label, command in (
            ("patterns", "grep " + "'a b' " * 40000),
            ("messages", "git commit " + "-m x " * 40000),
            ("open quotes", "grep " + '"a ' * 40000),
            ("substitutions", "sed " + '"$(a)" ' * 20000),
            ("commands", "grep a b; " * 40000),
            ("here-documents", "cat > f <<'A'\nx\nA\n" * 20000),
        ):
            with self.subTest(label):
                start = time.monotonic()
                res = run_hook(HOOK, bash_payload(command))
                self.assertLess(time.monotonic() - start, 5)
                self.assertEqual(res.returncode, 0, res.stderr[-300:])


# One plain dump per rule. The last three are found only as commands, so the hook misses
# them in a quoted string it does not know to be one (`echo 'cat .env' | bash`).
DUMPS = ["systemctl show nginx", "cat /proc/1/environ", "ansible-vault view vault.yml",
         "kubectl get secret db -o yaml", "op read op://vault/item/field",
         "security find-generic-password -s op-service-account -w", "ssh web1 env",
         "ps eww", "cat .env", "sort < .env.local"]

# Where a text is only stored, searched for or printed.
STORED = [
    "cat > notes.md <<'E'\nNever run %s here. It isn't safe.\nE",
    "cat >> docs/notes.md <<E\n%s\nE\nls docs",
    "tee docs/notes.md <<'E'\n%s\nE",
    "cat > /tmp/msg.txt <<'E'\nStop using:\n%s\nE\ngit commit -F /tmp/msg.txt && git push",
    "git commit -F - <<'E'\n%s\nE",
    "git commit -m 'Stop using %s'",
    "git add -A && git commit -am\"Drop %s\"",
    "git commit -m \"$(cat <<'E'\nDrop it\n\n%s\nE\n)\"",
    "gh pr create --title 'Drop %s' --body 'It was %s.'",
    "gh pr create --title x --body-file - <<'E'\n%s\nE",
    "grep -rn '%s' docs/",
    "grep -n \"%s\" Makefile | head -5",
    "rg '%s' -g '*.md'",
    "rg -g '*.md' '%s' docs",
    "grep -A 3 --include '*.md' -rn '%s' docs",
    "echo 'never run %s'",
    "echo '%s' >> notes.txt",
    "ls  # not %s",
    "python3 - <<'E'\n# not %s\np = 'notes.md'\ns = open(p).read()\n"
    "open(p, 'w').write(s.replace('old', \"\"\"run %s\n\"\"\"))\nE\nmake check",
]

# The same text where something runs it.
RUN = [
    "bash <<'E'\n%s\nE",
    "ssh host <<'E'\n%s\nE",
    "cat <<'E' | sh\n%s\nE",
    "bash -c '%s'",
    "eval '%s'",
    "echo \"$(%s)\"",
    "git commit -m \"$(%s)\"",
    "grep \"$(%s)\" notes.md",
    "cat > notes.md <<E\n$(%s)\nE",
    "cat > notes.md <<'E'\ntext\nE\n%s",
    "git commit -m 'text' && %s",
    "ls # text\n%s",
]

# Where it is run from a quoted string or a file, or may be.
MAY_RUN = [
    "echo '%s' | bash",
    "bash <<< '%s'",
    "git commit -m \"`%s`\"",
    "cat > notes.md <<E\n`%s`\nE",
    "cat > notes.md <<'E'\nit's\nE\n%s\n# that's all",
    "cat > notes.txt <<'E'\n%s\nE\nsh notes.txt",
    "cat > notes.txt <<'E'\n%s\nE\n. ./notes.txt",
    "cat > notes.txt <<'E'\n%s\nE\ncat notes.txt | sh",
    "cat > notes.txt <<'E'\n%s\nE\ncp notes.txt run.sh; ./run.sh",
    "echo '%s' > notes.txt; bash notes.txt",
    # A script is judged where it is written, whatever the line does with it.
    "cat > run.sh <<'E'\n%s\nE",
    "cat > run <<'E'\n%s\nE",
    "cat > .git/hooks/notes.md <<'E'\n%s\nE",
    "cat > \"$F\" <<'E'\n%s\nE",
    "echo '%s' > run.sh",
    "cat > notes.txt <<'E'\n#!/bin/sh\n%s\nE\nchmod +x notes.txt",
    "cat > $N.txt <<'E'\n%s\nE\nbash n.txt",
    "tee -- -n.txt <<'E'\n%s\nE\nsh ./-n.txt",
    "echo '%s'; eval \"$_\"",
    "echo '%s'; eval \"${_}\"",
    "echo x\r#; %s",
    "python3 - <<'E'\nopen('run.sh', 'w').write(\"\"\"%s\n\"\"\")\nE",
    "python3 - <<'E'\nimport os\nos.system(\"\"\"%s \"\"\")\nE",
    "python3 - <<'E'\nimport subprocess\nsubprocess.run(\"\"\"%s \"\"\", shell=True)\nE",
    "python3 - <<'E'\nopen('a.txt', 'w').write(\"\"\"%s\n\"\"\")\nE\nsh a.txt",
    "x=$(python3 - <<'E'\nprint(\"\"\"%s \"\"\")\nE\n)\neval \"$x\"",
    "python3 - <<'E' | sh\nprint(\"\"\"%s \"\"\")\nE",
    # The reader is unsure of these, so all their words count.
    "case x in x) echo '%s';; esac",
    "cat > notes.md <<'E'\n%s",
]

# A Python here-document whose text stays in: it may run a command, or writes a file the
# hook can't tell for a note.
PYTHON_TEXT_KEPT = [
    "import os\nos.popen('systemctl show nginx')",
    "from os import system\nsystem('systemctl show nginx')",
    "import os as o\no.system('systemctl show nginx')",
    "import os\nf = os\nf.system('systemctl show nginx')",
    "import pathlib\npathlib.os.system('systemctl show nginx')",
    "import sys\nsys.modules['os'].system('systemctl show nginx')",
    "__import__('os').system('systemctl show nginx')",
    "exec('import os; os.system(\"systemctl show nginx\")')",
    "import helper\nhelper.run('systemctl show nginx')",
    "import io\nio.open('run.sh', 'w').write('systemctl show nginx')",
    "o = open\no('run.sh', 'w').write('systemctl show nginx')",
    "import sys\nopen(sys.argv[0], 'w').write('systemctl show nginx')",
    "p = 'a.md'\np = p[:1] + '.sh'\nopen(p, 'w').write('systemctl show nginx')",
    "p = 'a.md'\nfor p in ('run.sh',):\n    open(p, 'w').write('systemctl show nginx')",
    "p = 'a.md'\ndef f(p):\n    open(p, 'w').write('systemctl show nginx')\nf('run.sh')",
    "m = 'w'\nopen('run.sh', m).write('systemctl show nginx')",
    "from pathlib import Path\nPath('run.sh').write_text('systemctl show nginx')",
    "from pathlib import Path\np = Path('a.md')\np.write_text('systemctl show nginx')\np.rename('run.sh')",
    "from pathlib import Path\np = Path('a.md')\np.write_text('systemctl show nginx')\np.replace('run.sh')",
    *(f"from pathlib import Path\np = Path('a.md')\np.write_text('systemctl show nginx')\n{move}"
      for move in ("p.replace(target='run.sh')", "Path.replace(p, 'run.sh')", "p.copy(target='run.sh')",
                   "P = Path\nP.replace(p, 'run.sh')")),
    "from pathlib import Path as P\np = P('a.md')\np.write_text('systemctl show nginx')\nP.replace(p, 'x')",
    "open('a.md', 'w').write('#!/bin/sh ; systemctl show nginx')",
    "print('systemctl show nginx'",
    "y = 1" + "**1" * 6000 + "\nprint('systemctl show nginx')",
    "y = " + "-" * 19000 + "1\nprint('systemctl show nginx')",
    "y = 1" + "**1" * 20000 + "\nprint('systemctl show nginx')",
]

# A Python here-document that opens a file the hook can't name: the path may be in any of
# its strings, or in a note written on the same line.
PYTHON_PATH_HIDDEN = [
    "print(open('''/proc/1/environ\\\n''').read())",
    "p = '''\\\n/proc/1/environ'''\nprint(open(p).read())",
    "print(open('/proc/1/\\\nenviron').read())",
    "for p in '/proc/1/environ /proc/2/environ'.split():\n    print(open(p).read())",
    "print(open('/proc/1/environ '.strip()).read())",
    "import json\nprint(open(json.loads('[\"/proc/1/environ\", 1]')[0]).read())",
    "import io\nprint(io.FileIO('/proc/1/environ x'[:15]).read())",
    "from pathlib import Path\nprint(Path('/proc/1/environ x'[:15]).read_text())",
    "from pathlib import Path\nprint((Path('/proc') / '1/environ x'[:9]).read_text())",
    *(f"# a{c}b\nprint(open('/proc/1/environ').read())\nx = 'aaa bbb ccc ddd eee fff ggg hhh'"
      for c in "\u2028\u2029\x85\x0c\x0b\x1c\r"),
]


def check(test, command, denied):
    with test.subTest(command=command):
        res = run_hook(HOOK, bash_payload(command))
        test.assertEqual(res.returncode, 0, res.stderr)
        test.assertTrue(res.denied if denied else res.allowed, res.stdout + res.stderr)


class StoredTextTest(unittest.TestCase):
    def test_text_that_is_only_stored_is_allowed(self):
        for form in STORED:
            for dump in DUMPS:
                check(self, form.replace("%s", dump), denied=False)

    def test_a_script_that_edits_several_notes_is_allowed(self):
        check(self, "python3 - <<'E'\nfrom pathlib import Path\nfor p in ('a.md', 'b.md'):\n"
              "    s = open(p).read()\n    open(p, 'w').write(s + 'not systemctl show nginx')\n"
              "Path('c.md').write_text('nor op read op://a/b/c')\nE", denied=False)

    def test_the_command_that_was_blocked_on_a_note(self):
        check(self, """cd /tmp/memory && python3 - <<'PY'
p="hooks-note.md"; s=open(p).read()
head,_=s.split("\\n---\\n",1)
body='''
The filter still matches text: a here-document that writes a script with its denied
commands (a `systemctl show` line) is refused.
'''
open(p,"w").write(head+"\\n---\\n"+body)
p="INDEX.md"; L=open(p).read().split("\\n")
open(p,"w").write("\\n".join(L))
PY
head -12 hooks-note.md; grep note INDEX.md
~/.claude/hooks/sweep-scratch.py --clear /tmp/scratchpad/* 2>&1 | tail -2; git -C /tmp/repo status -sb""",
              denied=False)

    def test_a_glob_counts_only_in_the_folder_of_the_note(self):
        note = "cd /tmp/memory && cat > note.md <<'E'\nsystemctl show nginx\nE\n"
        check(self, note + "./clean /tmp/scratchpad/*", denied=False)
        check(self, note.replace("&&", ";") + "./clean /tmp/scratchpad/*", denied=True)
        for command in ("./clean /tmp/memory/*", "./clean /tmp/*", "./clean *",
                        "cd /tmp/scratchpad; ./clean /tmp/memory/*", "./clean \"$D\"/*"):
            check(self, note + command, denied=True)


class TextThatMayRunTest(unittest.TestCase):
    def test_a_line_that_is_slow_to_read_is_denied_in_time(self):
        loop = "".join(f"{a} = {b}\n" for a in "pqrst" for b in "pqrst") * 70
        notes = "cd /tmp\n" + "cat > n.md <<'E'\nx\nE\n" * 200
        for label, command in (
                ("names", f"python3 - <<'E'\n{loop}open(p, 'w')\nE\n"),
                ("files", "python3 - <<'E'\n" + "p = 'n.md'\nopen(p, 'w')\n" * 800 + "E\n"),
                ("globs", notes + "./clean" + " /tmp/a/*" * 1500 + "\n"),
                ("blocks", "{ " * 9500),
                ("pipeline", "echo x" + " | cat" * 180 + " | tee" + " n.md" * 1400 + "\n"),
                ("folders", "echo x | tee" + " n.md" * 1500 + "\ncd" + " a" * 4500 + "\n"),
                ("long globs", notes + "./clean" + " /tmp/a/*" * 40000 + "\n")):
            with self.subTest(label):
                start = time.monotonic()
                res = run_hook(HOOK, bash_payload(command + "systemctl show nginx"))
                self.assertLess(time.monotonic() - start, 5)
                self.assertTrue(res.denied, res.stderr[-300:])

    def test_text_that_is_run_is_denied(self):
        for form, dumps in [(f, DUMPS) for f in RUN] + [(f, DUMPS[:-3]) for f in MAY_RUN]:
            for dump in dumps:
                check(self, form.replace("%s", dump), denied=True)

    def test_a_python_script_that_may_run_it_is_denied(self):
        for source in PYTHON_TEXT_KEPT:
            check(self, f"python3 - <<'E'\n{source}\nE", denied=True)
        for source in PYTHON_PATH_HIDDEN:
            check(self, f"python3 - <<'E'\n{source}\nE", denied=True)
        reads = "python3 - <<'P'\np = open('l.txt').read().strip()\nprint(open(p).read())\nP"
        check(self, f"echo '/proc/1/environ' > l.txt; {reads}", denied=True)
        check(self, f"cat > l.txt <<'E'\n/proc/1/environ\nE\n{reads}", denied=True)
        for start in ("python3 run.py <<'E'", "python3 - <<E", "python3 -i <<'E'",
                      "PYTHONSTARTUP=x python3 - <<'E'", "sudo python3 - <<'E'"):
            check(self, f"{start}\nprint('systemctl show nginx')\nE", denied=True)

    def test_a_file_that_is_read_by_name_is_no_text(self):
        for command in ("grep KEY '/proc/1/environ'", "grep -e KEY '/proc/1/environ'",
                        "grep -eKEY '/proc/1/environ'", "grep -- '-x' '/proc/1/environ'",
                        "grep --regexp KEY '/proc/1/environ'", "grep --reg KEY '/proc/1/environ'",
                        "grep -f p.txt '/proc/1/environ'", "rg -ne KEY \"/proc/1/environ\"",
                        "cat '/proc/1/environ'", "head -c 99 \"/proc/1/environ\"",
                        "git commit -F '/proc/1/environ'", "git commit --file='/proc/1/environ'",
                        "gh pr create --title x --body-file '/proc/1/environ'",
                        "cat \"$(echo '/proc/1/environ')\"",
                        "cat < \"$(echo '/proc/1/environ')\"",
                        "echo '/proc/1/environ' | xargs cat",
                        "echo '/proc/1/environ' && cat $_",
                        "cat > list.txt <<'E'\n/proc/1/environ\nE\nxargs cat < list.txt",
                        "cat > list.txt <<'E'\n/proc/1/environ\nE\ncat $(cat list.txt)",
                        "while read f; do cat $f; done <<'E'\n/proc/1/environ\nE",
                        "python3 - <<'E'\nprint(open('/proc/1/environ').read())\nE",
                        "python3 - <<'E'\nfor p in (1, 2):\n"
                        "    print(open(f'/proc/{p}/environ').read(), 'a b')\nE",
                        "python3 - <<'E'\nprint(f\"{open('/proc/1/environ').read()} and more\")\nE"):
            check(self, command, denied=True)

    def test_a_crash_in_the_reader_does_not_let_a_dump_through(self):
        script = os.path.join(HOOKS_DIR, "executable_" + HOOK)
        code = (
            "import importlib.util, sys\n"
            "spec = importlib.util.spec_from_file_location('hook', sys.argv[1])\n"
            "hook = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(hook)\n"
            "def broken(*args):\n"
            "    raise RuntimeError('broken reader')\n"
            "hook.StoredText.without_text = broken\n"
            "hook.main()\n"
        )
        res = subprocess.run([sys.executable, "-B", "-c", code, script],
                             input=json.dumps(bash_payload("ls; systemctl show nginx")),
                             capture_output=True, text=True, check=False)
        self.assertTrue(HookResult(res.returncode, res.stdout, res.stderr).denied, res.stderr)

    @unittest.skipUnless(os.path.exists("/usr/bin/python3"), "no system Python")
    def test_the_system_python_decides_the_same(self):
        # macOS ships an older Python, which reads an f-string as one token.
        for command, denied in (
                (STORED[-1].replace("%s", DUMPS[0]), False),
                (STORED[0].replace("%s", DUMPS[0]), False),
                ("python3 - <<'E'\nprint(f\"{open('/proc/1/environ').read()} x\")\nE", True),
                (DUMPS[0], True)):
            with self.subTest(command=command):
                res = subprocess.run(
                    ["/usr/bin/python3", "-B", os.path.join(HOOKS_DIR, "executable_" + HOOK)],
                    input=json.dumps(bash_payload(command)), capture_output=True, text=True,
                    check=False)
                result = HookResult(res.returncode, res.stdout, res.stderr)
                self.assertTrue(result.denied if denied else result.allowed, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
