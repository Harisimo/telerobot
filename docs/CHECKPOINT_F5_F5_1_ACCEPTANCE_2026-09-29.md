# Checkpoint F5/F5.1 — spatial orientation mapping + teleop simulator (physical acceptance)

Date: 2026-09-29. Branch: `b7.1-salvaged-hardening`.

## Physical acceptance (hardware, right arm, W session)

- Permanent spatial-world orientation mapping physically accepted
  (2026-09-29); it replaces the accepted temporary World candidate and
  the temporary selector is removed.
- Right-arm full left↔right sweep accepted; EE endpoint position fidelity
  accepted.
- Orientation dramatically improved; desired World semantics confirmed —
  behaves like the accepted temporary World candidate.
- Natural Arc compatible; its positional exaggeration remains a separate
  later tuning issue.
- Permanent simulator adopted (`scripts/dev/teleop_sim.py`,
  `docs/TELEOP_SIMULATION.md`): mapping + IK modes drive the real
  production math. Hardware remains final acceptance for servo dynamics,
  backlash, latency, and contact behavior.

## Known remaining F issues (open, not solved here)

- Stale-input integration; Balanced-smoothing precision-toggle jump.
- Arc exaggeration; clamp UI/consolidation; diagnostics cleanup.
- Startup log spam; extreme-nod IK/posture niceties.

This note records observed hardware acceptance, not
mathematical/physical perfection.
