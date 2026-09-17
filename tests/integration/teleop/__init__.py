"""Permanent hardwareless teleop harness: real backend stack, fake robot sink.

Submodules (import explicitly; nothing heavy is imported here):

- ``no_hardware`` -- guard blocking real hardware access;
- ``fake_robot`` -- ``FakeRobotActionSink`` record-only robot double;
- ``resolver`` -- Python mirror of the browser ``bindings.js`` resolver;
- ``backend_stack`` -- real ``WebSocketServer`` + ``SingleController``
  assembly, logic clocks, and the ``run_server`` seam for later browser use;
- ``invariants`` -- registry of reusable invariant checks;
- ``scenarios`` -- lightweight scenario API (plain callables + registry);
- ``scenarios_b7`` -- the B7 scenario pack (registers ``b7_*`` scenarios);
- ``runner`` -- CLI (``python -m tests.integration.teleop.runner``).
"""
