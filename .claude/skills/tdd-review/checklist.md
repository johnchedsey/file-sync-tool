# Review checklist

## FileSync safety (blocking)

These are the "Non-negotiable rules" in CLAUDE.md. Read them there; this is where they tend to break.

- A source path reaches anything except `source.py`, or a source file is opened for more than reading.
- A write, move or delete bypasses `DestWriter`.
- A backup file is deleted or replaced without going to quarantine first.
- An unreadable, locked or cloud-only item is treated as missing.
- Preview writes something.
- A safety guard is skipped, loosened, or turned into a warning.
- An engine test doesn't use the source-snapshot fixture, or a test touches a real drive.

## Python

- Mutable default arguments, or mutable class attributes shared between instances.
- A lambda or inner function in a loop that captures the loop variable.
- `is` used to compare values. Keep it for `None` and other singletons.
- `except Exception` or a bare `except` that hides a failure, or an error re-raised without its cause.
- Files, handles or database connections left open when something fails.
- A list searched inside a loop where a set would do. Libraries here have tens of thousands of files.
- A check followed by an action that assumes nothing changed in between (exists, then open).
- Windows paths: length, case, trailing dots and spaces, junctions, and `\\?\` prefixes.
- Qt objects touched from a worker thread instead of through a signal.

## Security

- A shell command built from text, or `shell=True` with a path or a name in it.
- SQL built from text instead of parameters.
- A path from a file or the user that can escape its folder through `..`, a junction or a symlink.
- Personal paths, secrets or tokens in code, tests or logs.

## Upkeep

- User-visible changes are under `## [Unreleased]` in `CHANGELOG.md`.
- A database change has a migration, a `SCHEMA_VERSION` bump and an upgrade test.
- CLAUDE.md and README.md still match the code.

The general Python and security items draw on
[code-review-skill](https://github.com/awesome-skills/code-review-skill) (MIT, © 2025 awesome-skills).
