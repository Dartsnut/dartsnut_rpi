# Issue tracker: Gitea

Issues and specs for this repo live as Gitea issues on the self-hosted instance at
`http://115.29.209.249:3000`, repo slug `daniel/dartsnut_rpi`.

Use the `tea` CLI for all operations. The login is named `work`; `tea` discovers it
from the `origin` remote automatically, so `-l work` is optional when run inside a
clone. Pass it explicitly when running outside the repo.

## Conventions

- **Create an issue**: `tea issues create --title "..." --description-file - -l work`
  (pipe the body on stdin; use `--description "..."` for short single-line bodies).
- **Read an issue**: `tea issues <index> -l work` — there is no `view` subcommand in
  `tea` 0.16.0; the bare index form is the detailed read. Comments are not included;
  fetch them separately with `tea comments list <index> -l work`.
  `--output json` is available on most subcommands and is preferable when parsing.
- **List issues**: `tea issues list -l work` lists open issues for the resolved repo.
  `--state all`, `--labels <name>`, `--author`, and `--output json` narrow the query;
  `--fields` selects columns, and `--kind pulls` reuses the same filters against PRs.
  `tea issues list --output json --state open -l work` is the machine-readable form.
- **Comment on an issue**: `tea comments add <index> --description "<body>" -l work`.
  Read existing comments with `tea comments list <index> -l work`; the returned IDs
  are what `tea comments edit` / `tea comments delete` accept.
- **Apply / remove labels**: `tea issues edit <index> --add-labels "..." -l work` /
  `--remove-labels "..."`. Label names are comma-separated.
- **Close**: `tea issues close <index> -l work`, followed by a comment if the reason
  needs recording. `tea issues reopen <index>` reverses it.
- **Create a label**: `tea labels create --name "..." --color "#RRGGBB" --description "..." -l work`.

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as
feature requests; `/triage` reads this flag.)_

When set to `yes`, PRs run through the same labels and states as issues, using the
`tea` equivalents:

- **Read a PR**: `tea pulls <index> -l work` for the body and metadata;
  `tea comments list <index> -l work` for the thread.
- **Read a PR's diff**: `tea api /repos/daniel/dartsnut_rpi/pulls/<index>.diff -l work`.
  `--fields diff` works only on `tea pulls list` and yields a browser URL, not the
  diff text; the single-PR read ignores `--fields` entirely.
- **List PRs for triage**: `tea pulls list --output json --state open -l work`, then
  filter on author in the returned JSON.
- **Comment / label / close**: `tea comments <index>`, `tea pulls edit <index>
  --add-labels`, `tea pulls close <index>`.

Gitea, like GitHub, shares one number space across issues and PRs, so a bare `#42`
may be either. Resolve with `tea pulls 42` and fall back to `tea issues 42`.

## When a skill says "publish to the issue tracker"

Create a Gitea issue as in **Create an issue** above, then apply the requested
labels. Report the issue number and URL back to the user.

## When a skill says "fetch the relevant ticket"

Read it as in **Read an issue** above.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

Gitea has no native sub-issue relationship, so every child carries a
`Part of #<map>` line at the top of its body, and the map body holds a task list of
its children.

- **Map**: a single issue labelled `wayfinder:map`, holding the
  Notes / Decisions-so-far / Fog body.
- **Child ticket**: an issue with `Part of #<map>` as its first body line, listed in
  the map's task list. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`).
  Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: no native dependency support, so a `Blocked by: #<n>, #<n>` line near
  the top of the child body. A ticket is unblocked when every blocker is closed —
  check with `tea issues <n> --output json`.
- **Frontier query**: list the map's open children (`tea issues list --state open
  --output json -l work`, scoped to the task list's indices), drop any with an open
  blocker or an assignee; first in map order wins.
- **Claim**: `tea issues edit <n> --set-assignees howlingpan -l work`, the session's
  first write. Use the explicit login: `@me` is not resolved (`--set-assignees @me`
  sends a literal `"@me"` and 500s) and `--add-assignees` / `--remove-assignees`
  hit a 404 on this server. `--set-assignees ""` does not clear either — unassign
  with `tea api -X PATCH -d '{"assignees":[]}' -l work /repos/daniel/dartsnut_rpi/issues/<n>`.
- **Resolve**: `tea comments add <n> -l work < body.md` (stdin; `--description-file`
  does not exist on `comments`), then `tea issues close <n>`,
  then append a context pointer (gist + link) to the map's Decisions-so-far.
