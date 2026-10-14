# AGENTS.md

## Agent skills

### Issue tracker

Issues and specs live as Gitea issues on the self-hosted instance at
`http://115.29.209.249:3000` (`daniel/dartsnut_rpi`), driven by the `tea` CLI with
the `work` login. See `docs/agents/issue-tracker.md`.

### Triage labels

The five canonical triage roles use their default strings (`needs-triage`,
`needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`), plus the `bug` and
`enhancement` category roles. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` and `docs/adr/` at the repo root. See
`docs/agents/domain.md`.
