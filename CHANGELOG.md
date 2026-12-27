# Changelog

All notable changes to cairn are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html); before 1.0, a breaking change bumps the
minor version. See [Versions and compatibility](README.md#versions-and-compatibility) for what
"breaking" means here and how to upgrade a node.

Versions 0.1.0 to 0.4.0 were reconstructed from the git history when versioning started (until
then every build reported 0.0.1); their tags point at the merge that closed each milestone.

## [Unreleased]

## [0.13.1] - 2026-12-27

### Changed

- Pending handoffs, and requests to delete or rename, are announced once: the `SessionStart` hook and
  the MCP instructions now tell the agent to mention them in its first reply and not to bring them up
  again unless the user asks. Agents kept repeating them at the end of their replies.

### Upgrading

- Nodes with their own MCP instructions (`[mcp] instructions`) have to make the same change in them.

## [0.13.0] - 2026-12-27

### Changed

- A handoff's closing date is in `closed:`, like every other doc's, instead of in a field named
  after its status (`taken: <date>`, `dropped: <date>`). `status` still says `taken` or `dropped`.
  Nothing to do by hand: the dates already in the log are read as `closed`, and the first command
  rebuilds the projection. Until it is upgraded, an older node syncs all the same, but its `cairn
  check` reports the handoffs a newer one archived as having no date.

## [0.12.1] - 2026-12-27

### Fixed

- The OAuth login page works in a browser. Its own `Referrer-Policy: no-referrer` made browsers send
  the form with `Origin: null`, which the server refuses ("This form can only be sent from its own
  page"), and its `form-action 'self'` kept them from following the redirect back to the client.
- With `--limited`, the login page says what the client will be able to do, instead of "reading,
  writing and deleting".

## [0.12.0] - 2026-12-27

### Added

- `cairn mcp --http --limited`: a server for an agent that should not have the whole run of the
  docs, such as a connector in the Claude apps. An edit cannot empty a doc or cut it to less than
  half of what another node last wrote; deleting, renaming, restoring and `cairn_check` are not
  served. `--hide-repo <repo>` (repeatable) leaves out the docs of a repo and the handoffs for it, and
  `--hide-name <pattern>` those whose name matches (`*vps_*`).
  Without `--limited` the server works as before.
- The `cairn_request` tool, only with `--limited`: asks to delete or rename a doc. The request stays
  in the doc's `request:` field, and `cairn next`, `cairn check` and the `SessionStart` hook show it
  until the doc is deleted or renamed, or the field is removed.
- `cairn undo --node <node> --since <date>`: takes every doc back to how it was before what that
  node wrote since then. It shows what it would do; `--apply` does it. Docs somebody else changed
  afterwards are left alone.

## [0.11.0] - 2026-12-25

### Added

- `cairn mcp --http --oauth --public-url https://<name>`: OAuth 2.1 for the HTTP server, so a
  custom connector in the Claude apps can connect with **OAuth** as its authentication and no
  request headers. Claude registers itself (dynamic client registration, only Claude's own
  callback is accepted) and you approve it on a login page with a passphrase and a TOTP code from
  an authenticator app; each code works once, and 10 failures in a row lock the login for 15
  minutes. Access tokens last an hour, refresh tokens 30 days and rotate on use (a reused one ends
  the session), all stored hashed under the data directory. `cairn mcp oauth setup` sets the
  passphrase and the TOTP secret (shown once, `--qr` draws it as a QR code with `qrencode`),
  `cairn mcp oauth sessions` lists the signed-in clients and `cairn mcp oauth revoke` ends them all.
  The static token keeps working, and becomes optional. See
  [Signing in with OAuth](README.md#signing-in-with-oauth).

## [0.10.0] - 2026-12-23

### Added

- `cairn next` (and the `cairn_next` tool): the open docs of a repo with their status, last change,
  estimate and unchecked items, plus the pending handoffs, to choose what to work on without
  opening each doc. It stores no priority and proposes no order.
- An `Estimate (<date>): ...` line (`Estimado` too) in a doc's Pending section: what finishing it
  is expected to cost. The built-in templates and MCP instructions ask for it; no doc needs it.

### Upgrading

- Nodes with their own templates or MCP instructions (`[docs] templates`, `[mcp] instructions`)
  have to add the estimate to them; `cairn defaults <folder>` exports the new ones.

## [0.9.0] - 2026-12-15

### Changed

- `cairn usage`: a session written down more than once no longer repeats what the previous line
  already counted. Each line counts tokens, output, turns, peak context, models and subagents
  since the previous line of that session, in any doc, so the lines of a session add up to its
  total. The node keeps where the last line ended in `<data dir>/usage/<session>.json`; the first
  line of a session counts it all, as before. `--from-start` counts the whole session again, and
  `--json` adds `session_tokens` and `since`.

### Added

- `{total}` in the `[usage]` format: the tokens of the whole session. The default format shows it
  (`3 k tokens (81 output; 5 k in the session)`).

### Upgrading

- A custom `[usage] format` keeps working, but its `{tokens}` now means "since the previous line".
  Add `{total}` to it to also show the whole session.

## [0.8.0] - 2026-12-14

### Added

- `cairn mcp --http`: the MCP server over Streamable HTTP, for agents that do not run on a node
  (Claude Code on the web, a custom connector in the Claude apps). Every request needs
  `Authorization: Bearer <token>`, from `--token-file` or `CAIRN_MCP_TOKEN` (at least 32
  characters); it listens on `127.0.0.1:8738` by default, for a reverse proxy that adds TLS, and
  `--allowed-host` limits the `Host` headers it accepts. Over HTTP the instructions ask the agent
  to pass `repo=`. The stdio server is unchanged. See
  [Serving the MCP over HTTPS](README.md#serving-the-mcp-over-https).

## [0.7.0] - 2026-12-09

### Added

- `cairn usage`: what a Claude Code session spent, read from its transcript: tokens processed
  (input, cache written and read, output), the peak context (the largest request of the main
  conversation, how full its window got), turns, models, and what its subagents spent. With no
  `--session` it reads the current one (`CLAUDE_CODE_SESSION_ID`); `--doc` appends one line to
  that doc's usage section, `--note` says what the session was about, `--json` gives it all.
- `cairn append <doc>`: text at the end of a section (created at the end of the body if there is
  none), from `--text` or `--stdin`. Default section: `[usage] section`, "Usage".
- `[usage]` in the config: `section` and `format` (the line, with `{date}`, `{session}`,
  `{tokens}`, `{output}`, `{peak}`, `{turns}`, `{models}`, `{subagents}` and `{note}`).

## [0.6.2] - 2026-11-29

### Fixed

- The "Links over time" diagram in the web view: arcs over a lane no longer go off the top and
  get cut off, several arcs into one doc nest at different heights and land apart instead of
  drawing over each other, and an edge to another lane runs in the space between the lanes
  instead of under the nodes of its own lane.

## [0.6.1] - 2026-11-29

### Fixed

- `search --fts` (and `cairn_search` with `fts=true`) no longer fails on a word with punctuation:
  `timetrack-deploy` was read by FTS5 as a column named "deploy", and `pronostic.ar` or
  `deploy.sh` were a syntax error. A query that FTS5 rejects is tried again with those words as
  phrases (`"timetrack-deploy"`); operators, phrases and prefixes are kept.

## [0.6.0] - 2026-10-24

### Added
- `cairn rename <doc> <new-name>` (and `cairn_rename`): a new name for a doc, with the mentions of
  the old one replaced in the body and front-matter of every doc. Links go by id and keep
  working, and the old name still finds the doc.
- `cairn delete <doc> [reason]` (and `cairn_delete`, marked destructive): the doc leaves `list`,
  `search`, `show`, the web view and the handoffs, and its name is free again. Its events stay
  in the log, so `cairn restore <doc>` (and `cairn_restore`) brings it back; `cairn restore` with
  no doc lists the deleted ones. `check` tells a link to a deleted doc apart from a broken one.

### Upgrading
- `rename`, `delete` and `restore` are new event operations: a node on an older version keeps
  them out of its projection (and `check` reports them) until it is upgraded. Upgrade every node.

## [0.5.0] - 2026-10-22

### Added
- `cairn serve`: a local, read-only web view of the docs on 127.0.0.1, with markdown rendering
  (the `serve` extra), a home with a tab per repo and docs as cards, a filter bar, a doc side
  panel with timeline and activity, mermaid diagrams, and the doc's group of links as a diagram.
- `cairn link`, to link two docs by hand.
- A changelog, release tags and GitHub Releases. CI fails a pull request that changes `src/`
  without an entry under `[Unreleased]` (the `no-changelog` label skips the check), and a test
  keeps `__version__` equal to the latest released version here.
- The sync greeting carries the cairn version. Nodes on different versions keep syncing (the
  protocol decides that), and `cairn sync` shows a notice naming the node left behind, even with
  `--quiet`.

### Fixed
- The first open after an upgrade rebuilds the projection. Events an older version could not read
  used to stay out of it after the upgrade, until a manual `cairn rebuild`. An older version still
  running (an MCP server started before the upgrade) leaves the projection alone.
- A doc created outside any repo gets `repo: cross-repo` explicitly.

### Upgrading
- From any earlier version, `cairn --version` reported 0.0.1. Reinstall from the tag (see the
  README) and restart the open Claude Code sessions; the projection rebuilds itself.

## [0.4.0] - 2026-10-19

### Changed
- **BREAKING**: the data vocabulary is canonical in English. Front-matter fields, statuses and
  link kinds are written in English (`type`, `status`, `note`, `in_progress`, `discarded`, ...).
  Older logs keep their Spanish names and are read as aliases, forever; hand input with the old
  names is saved in English. A node older than 0.4.0 does not understand what a newer one writes:
  upgrade every node.
- **BREAKING**: CLI flags and positionals renamed without aliases (`--discard`, `--section`,
  `--lines`, `--by-repo`, `--to`, `weekly summary|full`), and so were the MCP tool parameters
  (`section`, `lines`, `full`, `by_repo`, `topic`, `type`, `discard`, `reason`, ...).
- **BREAKING**: the wip-doc tree moved out of the core: `import`, `export`, the wip-doc part of
  `check` and `integrate --replace-wip-doc` are now `cairn migrate wip-doc
  {import,export,check,unhook}`. `[docs] file_dirs` is empty by default.
- Messages, help, MCP texts and built-in templates are in English. Templates take `{title}`
  (and still `{titulo}`).
- The projection schema is version 2; a projection with another schema is dropped and rebuilt.

## [0.3.0] - 2026-10-15

### Added
- Every write (CLI or MCP, edits included) triggers a background sync, coalesced by a debounce
  (`[sync] debounce`, 5 s) and one run at a time per node.
- `cairn integrate systemd`: a user timer that syncs every `[sync] interval` minutes (15).
- `close --descartar "reason"` leaves a doc closed as discarded without finishing it.

## [0.2.0] - 2026-10-07

### Added
- `cairn_show` returns a long doc as an outline and reads it by section or by line range; the CLI
  `show` gains the same options.
- FTS search shows the matching fragment, the total and whether the results were cut; regex
  search is capped.
- `list` grouped by repo, with counts and the last-modified date (the MCP default).
- `restore --old-key` checks a restoring node's old keys against fingerprints noted outside it;
  keys show SHA256 fingerprints.

## [0.1.0] - 2026-10-05

### Added
- Append-only event log per node and segment, with a canonical format and content hash; events
  are signed with the node's ed25519 key.
- SQLite + FTS5 projection rebuilt from the log; `init` and `rebuild`.
- Doc lifecycle, promote, search, check and handoffs as events, with per-type templates and the
  working repo resolved from the cwd.
- Revision history (`log`, `show doc@rev`, `diff`), `edit` with state and link guards, and import
  from / export to the wip-doc tree.
- `cairn mcp`, a stdio MCP server, and `cairn integrate claude-code` for the MCP and the
  SessionStart hook.
- Sync over ssh (`authorize`, `revoke`, remotes), divergent branches settled with `resolve`, key
  rotation and restore of a node from a peer.
- Every user preference comes from the config.

[Unreleased]: https://github.com/PPeitsch/cairn/compare/v0.13.1...HEAD
[0.13.1]: https://github.com/PPeitsch/cairn/compare/v0.13.0...v0.13.1
[0.13.0]: https://github.com/PPeitsch/cairn/compare/v0.12.1...v0.13.0
[0.12.1]: https://github.com/PPeitsch/cairn/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/PPeitsch/cairn/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/PPeitsch/cairn/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/PPeitsch/cairn/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/PPeitsch/cairn/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/PPeitsch/cairn/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/PPeitsch/cairn/compare/v0.6.2...v0.7.0
[0.6.2]: https://github.com/PPeitsch/cairn/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/PPeitsch/cairn/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/PPeitsch/cairn/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/PPeitsch/cairn/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/PPeitsch/cairn/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/PPeitsch/cairn/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/PPeitsch/cairn/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/PPeitsch/cairn/releases/tag/v0.1.0
