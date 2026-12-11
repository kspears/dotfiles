"""Behavior tests for dot_claude/hooks/executable_block-secret-dumps.py."""
import unittest

from hookrun import bash_payload, run_hook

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
    ("kubectl get -n x secret 2>/dev/null -o yaml", "kubectl get secret"),
    ("echo $(kubectl -n prod get secret db -o yaml)", "kubectl get secret"),
    ("(kubectl -n prod get secret db -o yaml)", "kubectl get secret"),
    ("cat /proc/self/env{h..j}ron", "/proc/<pid>/environ"),
    ("cat /proc/self/env[[:alpha:]]ron", "/proc/<pid>/environ"),
    ("cat /proc/self/env(i|x)ron", "/proc/<pid>/environ"),
    ("cat /proc/self/{status,limits,environ}", "/proc/<pid>/environ"),
    ("cat /pr[o]c/self/env*", "/proc/<pid>/environ"),
    ("cat /p*/self/environ", "/proc/<pid>/environ"),
    ("cd / && cat proc/self/environ", "/proc/<pid>/environ"),
    ("cat /proc/self/" + "{a,b}" * 10 + "env*", "/proc/<pid>/environ"),
    ("shopt -s nocaseglob; cat /proc/self/ENVIRO?", "/proc/<pid>/environ"),
    ("e=env; cat /proc/1/${e}iron", "/proc/<pid>/environ"),
    ("cat /proc/1/(e)nviron", "/proc/<pid>/environ"),
    ("shopt -s extglob; cat /proc/1/+(e)nviron", "/proc/<pid>/environ"),
    ("cat /proc/self/env*", "/proc/<pid>/environ"),
    ("cat /proc/*/environ", "/proc/<pid>/environ"),
    ("cat /proc/self/e?viron", "/proc/<pid>/environ"),
    ("cat /proc/1/[e]nviron", "/proc/<pid>/environ"),
    ("cat /proc/1/[^x]nviron", "/proc/<pid>/environ"),
    ("cat /proc/1/[!x]nvir[o]n", "/proc/<pid>/environ"),
    ("cat /proc/self/env{iron,}", "/proc/<pid>/environ"),
    ("xxd \"/proc/self/env\"*", "/proc/<pid>/environ"),
    ("echo $(cat /proc/self/env*)", "/proc/<pid>/environ"),
    ("cd /proc/self && cat environ", "/proc/<pid>/environ"),
    ("cd /proc/1; xxd e*", "/proc/<pid>/environ"),
    ("f=environ; cat /proc/self/$f", "/proc/<pid>/environ"),
    ("cat /proc/$(" + "x" * 300 + ")/environ", "/proc/<pid>/environ"),
    ("op read op://vault/item/password", "op read"),
    ("op item get 'GitHub Token' --fields credential", "op read"),
    ("ssh web1 printenv", "printenv"),
    ("ssh -p 2222 web1 env", "printenv"),
    ("ssh web1 'env | sort'", "printenv"),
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
    "kubectl -n secrets get pods -o yaml",
    "kubectl get pods -n secret -o json",
    "kubectl get pods -o json && echo secret",
    "op item list",
    "op signin",
    "printenv PATH",
    "env | grep PATH",
    "ssh web1 uptime",
    "ssh web1 env FOO=bar ./run.sh",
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

    def test_malformed_envelopes_are_allowed(self):
        for payload in ("", "not json", "[]", {"tool_input": None},
                        {"tool_input": {"command": ["systemctl", "show"]}},
                        {"tool_input": "systemctl show nginx"},
                        {"tool_input": ["systemctl show nginx"]}):
            with self.subTest(payload=payload):
                res = run_hook(HOOK, payload)
                self.assertTrue(res.allowed, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
