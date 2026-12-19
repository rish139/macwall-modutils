# Working rules for this repository

This repository is (or is about to become) public. Its git history is part of the
published work, so commit discipline matters more than speed here.

## Commits

- **Do not commit unless asked.** Leave finished work in the working tree for the
  author to review; the author says when a change becomes a commit.
- **Few commits, each one deliberate.** Group related changes into a single
  logical commit — one change set, one message. No per-file commits, no WIP
  commits, no "fix typo" / "amend previous" follow-ups, no checkpoint spam.
- **Prefer folding over stacking while unpushed.** If the branch is ahead of
  `origin/main` and the new work belongs to an unpushed commit, amend or squash
  it into that commit instead of adding another.
- **Stage selectively.** Read `git status` and `git diff` before staging. Never
  `git add -A` / `git add .`; never sweep in `out/`, `logs/`, `cache/`,
  `upstream/`, `private/` or other ignored/scratch paths.
- **Never push.** Pushing is the author's call, always.
- **Messages are written as the author would write them:** plain language, what
  changed and why, matching the existing history's voice. Nothing else.
- **No AI fingerprints anywhere in the git record:** no `Co-Authored-By` naming
  an AI tool, model or vendor, no "generated with", no "assisted by", no model
  credit in messages, code, comments, docs or release notes. Only co-authors the
  author names themselves appear in a commit.
- **Check before any push is suggested:**
  `git log origin/main..HEAD --format=%B | grep -i 'co-authored-by'` must be
  empty, and the log should read like a person's history, not a batch tool's.

## Edits

- Keep the tree consistent: when a fact changes (versions, counts, names, file
  paths), update every document that states it in the same change.
- Do not rewrite history that is already pushed.
- Private notes belong under `private/` (gitignored), never in tracked files.
