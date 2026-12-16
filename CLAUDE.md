# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repository is

A personal collection of unrelated, standalone Python scripts (GPLv3). Each one lives at `<name>/<name>.py` in its own kebab-case folder. No script imports another, and there is no package, test suite, CI, lint configuration or requirements file. A script's description and usage belong in `<name>/README.md`, next to the script. `gitlab-add-to-group` and `gitea-create-users` are set up that way. The others are still described in sections of the root `README.md`, and the user is moving them into their folders bit by bit, so the root `README.md` will eventually be very short. Until a script has been moved, update its section in the root `README.md`. The one folder that is not a script is `_common/`: it holds example input files that several scripts share, so far `_common/emails.txt`.

## Sensitive files and deliberate examples

Sensitive files such as tokens, cookies or real e-mail lists belong in `.gitignore`, or outside the repository altogether. The exceptions are example files that the user keeps on purpose. Their values are deliberately incorrect, and they show what the real files look like. These are the confirmed examples:

- `gitlab-add-to-group/gitlab-access-token.env`: the token is the placeholder `glpat-YOUR-PAT-HERE`.
- `gitea-create-users/gitea-access-token.env`: the token is the placeholder `YOUR-GITEA-TOKEN-HERE`.
- `_common/emails.txt`: eight made-up addresses at `example.com`, shared by `gitlab-add-to-group` and `gitea-create-users`. It replaced `gitlab-add-to-group/emails.txt` (two made-up addresses) on 2026-12-16.

The rules:

- **Flag anything else that looks sensitive and ask about it.** This applies to new files and to credentials hard-coded in a script, for any script. Ask whether it is a deliberate example, and never assume that it is. Once the user confirms one, add it to the list above and to the pre-commit hook described below. Things already reviewed and fine to keep don't need flagging again: the salt and IP address in `ssh-known-hosts/ssh-known-hosts.py` come from someone else's snippet.
- **Keep checking the confirmed examples for real values.** The user may put real values into one while running the script and forget to take them out. Whenever a listed file shows up as new or modified in `git status`, or you read it for some other reason, check that its values are still placeholders. Compare it with the committed version (`git diff -- <file>`) once there is one, and with the description above until then. If a value looks real, flag it right away, before anything else in the task. Say which file and line changed and what kind of value it is, but don't quote the value.
- Don't add the confirmed examples to `.gitignore`, and don't replace their contents yourself.

## Running and checking scripts

The container's system `python3` has no third-party libraries, so run scripts through `uv` and name the dependencies with `--with`. Scripts that use only the standard library run with plain `python3`. Two import names differ from their PyPI names: `bs4` is `beautifulsoup4` and `gitlab` is `python-gitlab`. `gitlab-add-to-group.py` and `gitea-create-users.py` declare their dependencies in a PEP 723 `# /// script` block, so `uv run` needs no `--with` for them.

```sh
uv run --with requests website-availability/website-availability.py --help
uv run --with numpy vobsub-adjust/vobsub-adjust.py --help
uv run gitlab-add-to-group/gitlab-add-to-group.py --help
uv run gitea-create-users/gitea-create-users.py --help
python3 -m py_compile <name>/<name>.py
```

There are no tests. To check a change, run `--help` or a dry run, or run the script on scratch data in `/tmp`. The offline scripts can be run safely that way: `inspect-zip-archive`, `vobsub-adjust --info`, `srt-translation-generator`, `normalize-filenames` without `--not-a-drill`, and `create-folders-for-files` on a copy.

- **Don't run these to check a change, because they act on live services:** `get-possible-quiz-results` sends 1000 requests to a real website, `teams-leave-group --not-a-drill` sends a DELETE to Microsoft Graph, `gitlab-add-to-group` without `--dry-run` adds group members, `gitea-create-users` without `--dry-run` creates accounts and adds the new and the existing ones to a team, and `coub-likes-list` and `tinyurl` call their APIs.
- Some scripts take their input from placeholders hard-coded in the source rather than from arguments: `TEAM_ID` in `teams-leave-group`, the Coub cookie and output paths in `coub-likes-list`, `testID` in `get-possible-quiz-results`, `gxpsPath` in `oxps-to-pdf` (a Homebrew Cellar path) and the salt and host in `ssh-known-hosts`.
- Dry-run flags point opposite ways. `normalize-filenames` and `teams-leave-group` only report what they would do unless given `--not-a-drill`. `gitlab-add-to-group` and `gitea-create-users` make changes by default and only report with `--dry-run`.
- Some scripts write to the current directory, not to their target: `pack-the-folder` archives the current directory, and `normalize-filenames --not-a-drill` writes `<timestamp>-renamings-log.json` there unless `--no-log` is given. `gitea-create-users` writes the passwords of the accounts it creates to `created-users.txt` there, which is in `.gitignore`. It refuses to start while that file exists, even with `--dry-run`.

## Code style

There is no repo-wide convention, so keep the style of the script you are editing. The scripts fall into two groups:

- Scripts added from 2018 to July 2026 (`normalize-filenames`, `srt-translation-generator`, `parallelization-example`, `website-availability` and `teams-leave-group` show the full form) use camelCase names and type-annotated module-level variables. Their `argparse` setup has `prog=`, `RawDescriptionHelpFormatter`, `allow_abbrev=False` and `(default: %(default)s)` in help texts. The description carries a `Copyright (C) <first year>-{datetime.now().year}` / `Declaration of VAR` line, the version is set as `__version_info__`/`__version__`, and long strings are built with `" ".join((…))`.
- The four newest scripts (`vobsub-adjust`, `inspect-zip-archive`, `gitlab-add-to-group`, `gitea-create-users`, from November 2026 on) use snake_case names. `vobsub-adjust`, `gitlab-add-to-group` and `gitea-create-users` also have a module docstring and a `main()` function.

The user runs these scripts on their personal hosts (Arch Linux desktop, macOS laptop, Windows desktop), which usually have the latest Python. So a script may use current features and depend on packages that need a recent Python. The 3.12 floor in the user's notes is for CI/CD build agents, and it applies here only to a script that will also run on one. Examples in READMEs and docstrings call plain `python`, not `python3` or `uv run`. That is the user's preference, and `python` is symlinked to `python3` on all their hosts. The container has no `python`, so commands you run there yourself use `python3` or `uv run`. `ruff check <file>` is useful on the file you changed. Most existing scripts are not ruff-formatted (on 2026-12-15, ruff 0.17.6 with its default rules would reformat 17 of the 19 scripts and reported 93 findings), so `ruff format` would rewrite a whole file rather than just your change. This ruff version also formats Python code blocks in Markdown, so `ruff format .` would change `README.md` as well. A new script is the exception: `gitea-create-users` was written ruff-formatted and passes `ruff check` (2026-12-16). The default rules of this ruff version include `EXE001`, so a new script with a shebang gets the executable bit (`gitea-create-users.py` is 0755; the older scripts are mostly 0644 with a shebang).

## Adding a script

- Create `<name>/<name>.py` in a new kebab-case folder.
- Describe it in `<name>/README.md` and leave the root `README.md` alone. The root `README.md` gets no section, link or table-of-contents entry for the script, because the directory list already shows which scripts exist and links would only add maintenance. Follow `gitlab-add-to-group/README.md`: a `# <name>` heading, a short paragraph on what the script does, and a usage example in a `sh` block with `$ ` prompts.
- When a script moves to a repository of its own, it stays here as a one-line stub that prints the new location, and its description becomes a link to that repository (`generate-iconset` is an example).
- A script that takes a list of e-mails uses the shared `_common/emails.txt` in its README example (`../_common/emails.txt`) rather than a copy in its own folder.
- Commit subjects for new scripts so far have been `New: <name>` or `New script: <name>`.
