# dotfiles

Managed with [chezmoi](https://www.chezmoi.io/).

## Setup

```sh
sh -c "$(curl -fsLS get.chezmoi.io)" -- init --apply kevin
```

## What's included

- **zsh** — aliases, completion, prompt, plugins
- **neovim** — single-file config with lazy.nvim
- **tmux** — Ayu Dark theme
- **kitty** — terminal config
- **git** — global ignore that keeps `.env`, `*.pem`, and `*.key` files out of `git add .`
- **AI tools** — profile-aware Cursor, Claude Code, and Codex rules
- **Brewfile** — Homebrew dependencies (macOS)
- **AWS config** — templated per machine type

## Machine types

Chezmoi prompts for a machine type (`home` or `work`) on first init. Templates use this to conditionally include machine-specific config (e.g. Brewfile extras). `~/.zshrc` is a plain file: it sources `~/.zsh/machine.zsh`, which sets `DOTFILES_PROFILE`, and branches on that at startup. The variable is not exported, so scripts and other templates should keep using chezmoi's `.machine`.

## AI behavior profiles

Chezmoi selects a small instruction layer from the `machine` value:

| Profile | Behavior |
|---|---|
| `work` | Shared rules plus ticket branches, MR preparation, Quanata infrastructure rules, and work tooling guidance |
| `home` | Shared rules plus a GitHub workflow with criteria, sized reviews, and evidence (`skills/review-loop`) |

Shared Claude and Codex instructions are rendered from `.chezmoitemplates/ai/`. `~/AGENTS.md`
is the main file: `~/.claude/CLAUDE.md` imports it and adds only Claude-specific rules, so Claude
loads it once. Codex cannot import files, so `~/.codex/AGENTS.md` is rendered from the same templates.
Cursor keeps separate `.mdc` files because it supports scoped rules.

## AI skill catalogs

Home and work skills are separate catalogs, and nothing is shared between them.
If both environments need a skill, keep an explicit copy in each.

Home machines use `skills/` in this repository. Chezmoi symlinks
each skill into `~/.claude/skills/` and `~/.codex/skills/`, so `chezmoi apply` is
the whole install step and `chezmoi update` is the whole update step. Adding a
skill means adding its directory plus a `symlink_<name>.tmpl` under
`dot_claude/skills/` and `dot_codex/skills/` — see `skills/README.md`.

Work machines use the company AI Spellbook repository, managed by its own
`spellbook` CLI and outside chezmoi entirely:

```sh
spellbook config set-repo https://gitlab.com/quanata/projects/ai/ai-spellbook
spellbook init --global --target cursor,claude,codex
spellbook update && spellbook sync --global --target cursor,claude,codex
```

`.chezmoiignore` wires up exactly one of the two per machine. Changing `machine`
changes which catalog is active; it does not migrate skills between them.

## Updating

```sh
chezmoi update
```

## Checking changes

```sh
just check
```

This is the same gate CI runs on every pull request. It renders the `home` and
`work` profiles into `build/render/` with a throwaway chezmoi config and
a temporary `HOME` (`run_` scripts are not executed, and your real home directory
is never touched), then:

- `just lint` runs `zsh -n`, `shellcheck`, `py_compile` and a JSON parse over the
  rendered files, picked by name and shebang
- `just test` runs the behavior tests for the Claude Code hooks in `tests/`

It needs `chezmoi`, `just`, `zsh`, `shellcheck`, `python3` and `git`. A template error in
any profile fails the gate, so it catches problems before anyone applies on that
kind of machine.

`just friction` is not part of the gate. It reads the Claude Code transcripts on this
machine and counts how often sessions waited on the user: turns ending in a question,
bare go-ahead replies, and hook denials and asks. `ci/friction.py` documents its options,
including a replay of old and new hooks over the commands in those transcripts.
