# C1–C4 UI Foundation Handoff

Accepted C1–C4 foundation commit: `0a2e406ae31a1c31859c5569de4a827632af6227`

Foundation tag: `checkpoint-c-ui-foundation-2026-09-08`

## Delivered

- **C1** added integration coverage for real dashboard event wiring, edit-guard
  confirmation, authenticated Supervisor/owner round trips, the transitive
  asset graph, and deliberate fault injection.
- **C2** introduced one dashboard asset manifest shared by HTTP serving,
  startup provenance checks, and Windows preflight.
- **C3** centralized the teleop settings payload contract so the Supervisor API
  and authoritative settings owner accept and reject the same keys and values.
- **C4** replaced duplicated teleop save listeners with one panel-scoped
  delegated listener while preserving Custom-field presentation, edit-guard
  ordering, and the existing whole-panel save path.

## Validation and acceptance

The C1 integration suite and focused dashboard, Supervisor, preflight,
settings-contract, syntax, compilation, and diff checks passed throughout the
four checkpoints. Final C4 validation reported 118 passing tests and 4 expected
dependency skips.

The user manually accepted C4 after testing the dashboard in no-robot/no-camera,
no-robot, and no-camera configurations, including the settings controls. No
problems were reported.

## Remaining UI work

C1–C4 are the accepted stabilization foundation. Future C5 work and optional
UI/UX polish have not begun. No new B work is included.

## Launchable checkpoint

Checkpoint time: `2026-09-08 20:14 +03:00` (`Europe/Sofia`)

Checkpoint tag: `checkpoint-c-ui-foundation-launchable-2026-09-08-2014`

Artifact pattern: `TeLeRobot-C-UI-Foundation-2026-09-08-2014-<short-sha>.zip`

Short description: **Launchable C1–C4 UI foundation with shared settings
wiring, integration-test safety net, asset manifest, and corrected Windows
package preflight.**

The follow-up repair launches Windows preflight as the package module
`launcher.windows_preflight` in every Python-selection branch and keeps the
installed launcher template synchronized. The focused launcher/preflight suite
passes 13 tests, and compilation and diff checks pass.

This checkpoint's dashboard foundation was runtime-tested and manually accepted
in the non-hardware modes described above. The preflight follow-up itself did
not operate a robot, start cameras, or perform new physical hardware validation.

The exact checkpoint commit, expanded ZIP filename, and ZIP SHA-256 are recorded
in the adjacent `.sha256` receipt and the checkpoint report. A ZIP cannot embed
its own final checksum without changing that checksum.
