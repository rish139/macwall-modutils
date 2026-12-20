# Contributing to MACWALL

Thanks for wanting to help. Cloning MACWALL and using it is fine; working on it together is what will
make it last, and every kind of help below counts.

## Ways to help

- **Report a mod.** Install a mod that isn't on the README's known-working list and say how it went,
  using the [mod report form](https://github.com/rish139/macwall-modutils/issues/new?template=mod-report.yml).
  Reports of mods that fail are as useful as reports of mods that work.
- **Offer another game build.** If you own the Steam, GOG or Mac App Store build on macOS, the
  [other-build form](https://github.com/rish139/macwall-modutils/issues/new?template=other-build.yml)
  starts the work of deriving and verifying that build.
- **Port or fix something.** A framework, a mod that ships a Windows `.dll` (In-World Navigation is
  waiting for an arm64 port), an open item from the README, the tools or the docs. Open an issue to
  talk it through first if the change is large; small fixes can go straight to a pull request.

## Ground rules

- **No game files and no mod files.** Neither is redistributed here, and neither should be attached
  to an issue or a pull request. `mods.yaml` is an install recipe; the mods come from their authors.
- **Windows mods stay untouched.** Fixes go to the lowest layer that owns the problem: a guard, a
  framework port, or a declared rule, and only as a last resort the mod itself, always declared on
  its manifest entry. [docs/WINDOWS_TO_MACOS_PORTING.md](docs/WINDOWS_TO_MACOS_PORTING.md) § 0
  explains the layers.
- **Evidence over guesses.** A compatibility rule needs evidence, or it is recorded as `declined`
  with its reason. A claim about a crash cites the log or the crash report it comes from.
- **One exact build per address set.** Keep the Mach-O UUID and `CFBundleVersion` gates; never widen
  a guard to a build it was not derived for.

## Before a pull request

- Run the self-tests: `python3 tools/macwall_admit.py --self-test`,
  `python3 tools/macwall_rules.py --self-test`, `python3 tools/macwall_remove.py --self-test`.
- If the console changed: `cd tui && cargo test`.
- If install paths changed, on a real install: `./scripts/verify.sh` and
  `python3 tools/macwall_reconcile.py --check`.
- Keep the docs in step: when a fact changes (a version, a count, a path), update every document that
  states it in the same change.
- Write commit messages in plain language: what changed and why.

## Reporting a crash

Include what you did just before it, the newest `red4ext/logs/*.log`, the top of the crash report in
`~/Library/Logs/DiagnosticReports/Cyberpunk2077-*.ips`, and the output of `./scripts/verify.sh`.
