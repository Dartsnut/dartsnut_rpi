# ADR 0001 — Accept AGPL-3.0 for the bundled Scratch 3 runtime

- **Status:** Superseded for new releases by [ADR 0006](0006-use-dartsnut-scratch-engine.md). Earlier distributions retain their obligations.
- **Date:** 2026-11-02
- **Deciders:** Dartsnut engineering

## Context

We want devices to run `.sb3` Scratch 3 projects. The options considered were:

1. **Bundle the official Scratch runtime** (`scratch-vm` + `scratch-render`,
   headless in Node) — exact fidelity, zero engine code written, but
   **AGPL-3.0-only** on all four `@scratch/*` packages.
2. **Reimplement the VM in Rust** — no copyleft, but ~33k lines and roughly
   9–18 engineer-months for full fidelity.
3. **Reimplement the VM in Python** — no copyleft, ~27k lines and roughly the
   same 9–18 months, though 1.4× cheaper than Rust and reusing Pillow/cairo.
4. **`pystage`** (MIT) — a transpiler, not a VM, with fidelity gaps; rejected
   earlier for that reason.

Benchmarks taken before this decision: headless `scratch-vm` + `scratch-render`
on `headless-gl` runs a real project at **0.75–1.7 ms/frame** (600–1300 fps
ceiling) with 343–388 MB RSS; a 297 MB `node_modules` including a Node runtime
is required. Performance is not the constraint. That 0.75–1.7 ms is the cost of
one step, not a delivery rate: the panel is 30 Hz and the VM steps at Scratch's
native 60 Hz, so the deliverable rate is 30 fps by design. The constraint is
license scope versus 9–18 months of engine work.

## Decision

Adopt **option 1**: bundle the official Scratch 3 runtime, and accept
AGPL-3.0-only for those components.

Scope of the acceptance:

- The `@scratch/*` packages are conveyed **unmodified**. This is load-bearing:
  §5 (modified sources) and §13 (remote network interaction) both key off
  modification, and neither applies to an unmodified dependency.
- AGPL does **not** extend to Dartsnut's own firmware, which communicates with
  the runtime over the existing shared-memory ABI as a separate process. The
  firmware remains MIT (see ADR 0002).
- We do **not** ship `scratch-gui`. The runtime is headless; there is no
  Scratch-authored UI to carry notices.

## Consequences

**Positive**

- Exact Scratch semantics, maintained upstream. No per-block compatibility
  matrix, no fidelity debt.
- The project format is stable and familiar to authors.

**Negative**

- AGPL-3.0 is a strong copyleft license. Anyone who receives the device can
  demand the Corresponding Source of the `@scratch/*` components. Because we
  convey them unmodified, that source is the published npm tarballs — but we
  must keep `THIRD_PARTY_NOTICES.md`, `LICENSE-AGPL-3.0.txt`, and each package's
  `LICENSE`/`TRADEMARK` intact in distribution.
- Every `@scratch/*` file we ever patch converts this into a §5 modification:
  a dated "modified" notice plus §13 network source offer become required. **Do
  not patch these packages.** If a change is unavoidable, treat it as a new
  licensing decision and revisit this ADR first.
- Node becomes a runtime dependency on the device (~261 MB production
  `node_modules` plus the Node binary). Provisioning strategy is a separate
  decision.

**Trademark**

The Scratch marks are the Scratch Foundation's. Our use is descriptive only:
Dartsnut is not affiliated with or endorsed by the Scratch Foundation, and
"Scratch" must not appear in product naming, branding, or on-device UI.

Descriptive references in developer documentation, code comments, and this
repository's own prose are fine, because they describe a file format rather than
a Dartsnut product. The on-device constraint is the operative one: any string a
player can see uses neutral wording ("Preparing game...", not "Preparing
Scratch..."), and no menu row, icon, or screen is named after Scratch.

## Alternatives rejected

- **Rust VM:** rejected on cost, not on principle. Revisit only if AGPL becomes
  unacceptable commercially, and then expect 9–18 months.
- **Python VM:** same rejection, marginally cheaper.
- **`pystage`:** translation quality was the original objection; unchanged.

## Follow-up

- `THIRD_PARTY_NOTICES.md` — written, covers §4 compliance and trademark.
- Node and `node_modules` provisioning and ABI pinning — decided: ADR 0004
  (install at launch) and ADR 0005 (vendor the tarball, pin the ABI).
