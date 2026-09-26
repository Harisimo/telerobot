const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// D3C step 1: manager-level frame coalescing + pending-send cancellation.
// controller-axes.js must stay untouched here (step 2 owns the tick site).
const managerSource = fs.readFileSync('src/telerobot/web_ui/js/websocket-manager.js', 'utf8');
const controllerAxesSource = fs.readFileSync(
  'src/telerobot/web_ui/js/components/controller-axes.js', 'utf8');

// ---- Static guards: wire shape / sequence / gates unchanged ----
for (const line of [
  'action: this.currentAction,',
  'sequence: this.controllerSequence,',
  'left: this.controllerData.left,',
  'right: this.controllerData.right',
]) {
  assert.ok(managerSource.includes(line), `FramePacket construction must keep "${line}"`);
}
assert.ok(managerSource.includes('this.controllerSequence += 1'),
  'sequence still advances only in sendControllerData');
assert.ok(managerSource.includes('updateControllerData(hand, pos, rot, joystickX = 0, enabled = false, extra = {}, frameTime = null)'),
  'updateControllerData gains a trailing frameTime=null parameter');
assert.ok(managerSource.includes('this._pendingFrameSend = null'),
  'pending coalesced frame state must exist');
assert.ok(managerSource.includes('_cancelPendingCoalescedSend()'),
  'pending-send cancellation helper must exist');
assert.ok(!controllerAxesSource.includes('frameTime'),
  'controller-axes.js must stay untouched in D3C step 1');

// ---- Harness: FakeWebSocket class so connect()/onclose/onerror/owner-flap
// handlers can be driven behaviorally ----
class FakeWebSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  static CLOSED = 3;
  static instances = [];
  constructor(url) {
    this.url = url;
    this.readyState = FakeWebSocket.OPEN;
    this.sent = [];
    this.onopen = null;
    this.onclose = null;
    this.onerror = null;
    this.onmessage = null;
    FakeWebSocket.instances.push(this);
  }
  send(value) { this.sent.push(JSON.parse(value)); }
  close() { this.readyState = FakeWebSocket.CLOSED; }
}

let now = 1000;
const allManagers = [];
function makeManager() {
  FakeWebSocket.instances.length = 0;
  const window = {
    location: { origin: 'http://localhost' },
    addEventListener() {},
    telerobotConfig: { d1bDiagnosticsEnabled: false },
  };
  const context = {
    window,
    WebSocket: FakeWebSocket,
    document: { querySelector() { return null; }, createElement() { return { click() {} }; } },
    performance: { now: () => now },
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    queueMicrotask,
    Map,
    Set,
    URL,
    Blob,
    fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  };
  vm.runInNewContext(managerSource, context, { filename: 'websocket-manager.js' });
  allManagers.push(window.webSocketManager);
  return { manager: window.webSocketManager, window };
}

async function connectManager(manager) {
  FakeWebSocket.instances.length = 0;
  const promise = manager.connect();
  const ws = FakeWebSocket.instances.at(-1);
  assert.ok(ws, 'connect() must construct a WebSocket');
  assert.equal(typeof ws.onopen, 'function', 'connect() must wire onopen');
  ws.onopen();
  await promise;
  assert.equal(manager.isConnected, true, 'connected after onopen');
  return ws;
}

// Drain queued microtask fallbacks (queueMicrotask runs before setImmediate).
async function flushMicrotasks() {
  await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
  await Promise.resolve();
}

const framePackets = (ws) => ws.sent.filter((m) => m && 'sequence' in m && 'action' in m);
const LEFT = (x) => [[x, 0, 0], [0, 0, 0, 1]];
const ID = [0, 0, 0, 1];

async function main() {
  // 1) Legacy arg-less update+send: immediate send, exact keys, no pending.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    const seqBase = manager.controllerSequence;
    manager.updateControllerData('left', [0.01, 0, 0], ID, 0, true);
    manager.updateControllerData('right', [0, 0, 0], ID, 0, false);
    assert.equal(ws.sent.length, 0, 'legacy update alone sends nothing');
    assert.equal(manager._pendingFrameSend, null, 'legacy update creates no pending frame');
    manager.sendControllerData();
    assert.equal(ws.sent.length, 1, 'legacy explicit send transmits immediately');
    assert.deepEqual(Object.keys(ws.sent[0]).sort(), ['action', 'left', 'right', 'sequence']);
    assert.equal(ws.sent[0].sequence, seqBase);
    await flushMicrotasks();
    assert.equal(ws.sent.length, 1, 'no microtask duplicate for legacy callers');
  }

  // 2) Non-finite frameTime tokens behave exactly like legacy callers.
  for (const token of [undefined, null, NaN, Infinity, -Infinity, 'x', {}]) {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, token);
    assert.equal(manager._pendingFrameSend, null, `token ${String(token)} must not arm coalescing`);
    assert.equal(ws.sent.length, 0, `token ${String(token)} must not auto-send`);
    await flushMicrotasks();
    assert.equal(ws.sent.length, 0, `token ${String(token)} schedules no fallback`);
  }

  // 3) Same-frame two-hand updates with a finite token: exactly ONE combined send.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    const seqBase = manager.controllerSequence;
    manager.updateControllerData('left', [0.11, 0, 0], ID, 0.1, true, { trigger: 0.7 }, 5000);
    assert.equal(ws.sent.length, 0, 'first hand of a frame waits for the second hand');
    assert.ok(manager._pendingFrameSend, 'first hand arms a pending frame');
    manager.updateControllerData('right', [0, 0.22, 0], ID, -0.2, false, { trigger: 0.3 }, 5000);
    assert.equal(ws.sent.length, 1, 'second hand completes the frame synchronously (one packet)');
    assert.equal(manager._pendingFrameSend, null, 'completed frame clears pending');
    const packet = ws.sent[0];
    assert.deepEqual(Object.keys(packet).sort(), ['action', 'left', 'right', 'sequence']);
    assert.equal(packet.sequence, seqBase, 'sequence +1 per emitted packet');
    assert.deepEqual(packet.left.pos, [0.11, 0, 0], 'payload carries the latest left cache');
    assert.deepEqual(packet.right.pos, [0, 0.22, 0], 'payload carries the latest right cache');
    assert.equal(packet.left.trigger, 0.7, 'extra fields flow through the combined packet');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 1, 'no microtask duplicate after a combined send');
  }

  // 4) Single hand + token: silence until the microtask fallback sends once.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    const seqBase = manager.controllerSequence;
    manager.updateControllerData('left', [0.5, 0, 0], ID, 0, true, {}, 6000);
    assert.equal(ws.sent.length, 0, 'single-hand frame waits for the fallback');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 1, 'microtask fallback emits the lone hand once');
    assert.equal(ws.sent[0].sequence, seqBase);
    assert.deepEqual(ws.sent[0].left.pos, [0.5, 0, 0]);
    assert.equal(manager._pendingFrameSend, null);
  }

  // 5) Same hand twice on one frame: latest cache wins, still one send.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 7000);
    manager.updateControllerData('left', [2, 0, 0], ID, 0, true, {}, 7000);
    assert.equal(ws.sent.length, 0, 'repeat hand on one frame sends nothing synchronously');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 1, 'repeat hand still yields exactly one packet');
    assert.deepEqual(ws.sent[0].left.pos, [2, 0, 0], 'latest-wins per hand');
  }

  // 6) Different frameTime: previous pending flushed once, then the new frame proceeds.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    const seqBase = manager.controllerSequence;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 8000);
    manager.updateControllerData('right', [0, 1, 0], ID, 0, false, {}, 8001);
    assert.equal(ws.sent.length, 1, 'new frame flushes the leftover single-hand frame synchronously');
    assert.equal(ws.sent[0].sequence, seqBase);
    assert.deepEqual(ws.sent[0].left.pos, [1, 0, 0], 'flushed packet preserves the surviving hand sample');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 2, 'new frame then emits via its own fallback');
    assert.equal(ws.sent[1].sequence, seqBase + 1, 'sequence stays +1 per packet');
    assert.deepEqual(ws.sent[1].right.pos, [0, 1, 0]);
  }

  // 7) Overwrite before the second hand arrives: combined packet uses latest caches.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 9000);
    manager.updateControllerData('left', [9, 0, 0], ID, 0, true, {}, 9000);
    manager.updateControllerData('right', [0, 0, 3], ID, 0, false, {}, 9000);
    assert.equal(ws.sent.length, 1);
    assert.deepEqual(ws.sent[0].left.pos, [9, 0, 0], 'payload built at send time (latest-wins)');
    assert.deepEqual(ws.sent[0].right.pos, [0, 0, 3]);
  }

  // 8) Explicit send subsumes a pending frame (no duplicate from the fallback).
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 10000);
    manager.sendControllerData();
    assert.equal(ws.sent.length, 1);
    assert.equal(manager._pendingFrameSend, null, 'explicit send cancels the pending frame');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 1, 'fallback must not duplicate an explicit send');
  }

  // 9) Neutral handshake cancels a pending frame and resets the sequence.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [4, 0, 0], ID, 0, true, {}, 11000);
    manager.sendNeutralControllerHandshake();
    assert.equal(framePackets(ws).length, 1, 'handshake emits one neutral packet');
    assert.equal(ws.sent[0].sequence, 0, 'handshake resets the sequence');
    assert.deepEqual(ws.sent[0].left.pos, [0, 0, 0], 'handshake neutralizes the cache');
    await flushMicrotasks();
    assert.equal(framePackets(ws).length, 1, 'no stale packet after the handshake');
  }

  // 10) Rearm: pending cleared, exactly one neutral packet, sequence preserved.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true);
    manager.updateControllerData('right', [0, 0, 0], ID, 0, false);
    manager.sendControllerData();
    const seqBase = manager.controllerSequence;
    ws.sent.length = 0;
    manager.updateControllerData('left', [7, 0, 0], ID, 0, true, {}, 12000);
    ws.onmessage({ data: JSON.stringify({ type: 'controller_rearm_required' }) });
    assert.equal(framePackets(ws).length, 1, 'rearm emits its neutral handshake');
    assert.equal(ws.sent[0].sequence, seqBase, 'rearm preserves the sequence namespace');
    await flushMicrotasks();
    assert.equal(framePackets(ws).length, 1, 'no stale packet after rearm');
  }

  // 11) Reconnect pre-reset cancels a pending frame; only the fresh handshake flows.
  {
    const { manager } = makeManager();
    let ws = await connectManager(manager);
    manager.disconnect();
    ws.sent.length = 0;
    manager.updateControllerData('left', [3, 0, 0], ID, 0, true, {}, 13000);
    assert.ok(manager._pendingFrameSend, 'update while disconnected still arms a pending frame');
    const promise = manager.connect();
    assert.equal(manager._pendingFrameSend, null, 'connect() pre-reset cancels the pending frame');
    ws = FakeWebSocket.instances.at(-1);
    ws.onopen();
    await promise;
    const framesAfterOpen = framePackets(ws).length;
    assert.equal(framesAfterOpen, 1, 'only the fresh handshake packet flows after reconnect');
    assert.equal(ws.sent[0].sequence, 0);
    await flushMicrotasks();
    assert.equal(framePackets(ws).length, 1, 'microtask must not replay the pre-reset frame');
  }

  // 12) Grip-release wall-clock gate: a pending frame armed by a lone hand
  // is cancelled by an explicit send, and the released hand still emits
  // exactly one neutral packet (no frame-count gate, purely wall-clock).
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    assert.equal(typeof manager.setMappingEditorActive, 'function',
      'mapping editor suspension hook still exists');
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 14000);
    assert.ok(manager._pendingFrameSend, 'lone hand arms a pending frame');
    manager.sendControllerData();
    assert.equal(manager._pendingFrameSend, null, 'explicit send cancels the pending frame');
    const framesAfterSend = framePackets(ws).length;
    assert.equal(framesAfterSend, 1, 'explicit send emits its single release frame');
    await flushMicrotasks();
    assert.equal(framePackets(ws).length, 1, 'no stale packet after the explicit send');
    ws.sent.length = 0;
    manager.updateControllerData('right', [0, 2, 0], ID, 0, true, {}, 14001);
    assert.ok(manager._pendingFrameSend, 'released updates still arm the coalescer');
    assert.equal(manager.setMappingEditorActive(true), true);
    assert.equal(manager._pendingFrameSend, null, 'mapping editor open cancels the pending frame');
    await flushMicrotasks();
    assert.equal(framePackets(ws).length, 0, 'mapping editor open emits no stale packet');
    assert.equal(manager.setMappingEditorActive(false), true);
  }

  // 13) Mapping editor open cancels without sending anything.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 15000);
    assert.equal(manager.setMappingEditorActive(true), true);
    assert.equal(manager._pendingFrameSend, null, 'mapping editor open cancels the pending frame');
    assert.equal(ws.sent.length, 0, 'mapping editor open sends nothing');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 0, 'microtask stays silent after mapping editor open');
    assert.equal(manager.setMappingEditorActive(false), true);
  }

  // 14) Disconnect: pending cancelled, only the lifecycle message, no FramePacket.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 16000);
    manager.disconnect();
    assert.equal(manager._pendingFrameSend, null, 'disconnect cancels the pending frame');
    assert.equal(framePackets(ws).length, 0, 'disconnect sends no FramePacket');
    assert.ok(ws.sent.some((m) => m.type === 'disconnect'), 'lifecycle disconnect marker still sent');
    await flushMicrotasks();
    assert.equal(framePackets(ws).length, 0, 'microtask stays silent after disconnect');
  }

  // 15) prepareIntentionalDisconnect alone cancels without sending.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 16500);
    manager.prepareIntentionalDisconnect();
    assert.equal(manager._pendingFrameSend, null);
    assert.equal(ws.sent.length, 0, 'prepareIntentionalDisconnect sends nothing itself');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 0);
  }

  // 16) Owner flap (owner=false on the open socket): cancel, no sends, microtask no-op.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 17000);
    ws.onmessage({ data: JSON.stringify({ type: 'controller_state', owner: false }) });
    assert.equal(manager._pendingFrameSend, null, 'owner flap cancels the pending frame');
    assert.equal(ws.sent.length, 0, 'owner flap sends nothing');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 0, 'microtask stays silent after owner flap');
  }

  // 17) AR session loss: pending cancelled; only handshake + disconnect marker flow.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 18000);
    manager.handleArSessionLoss();
    assert.equal(manager._pendingFrameSend, null, 'AR loss cancels the pending frame');
    assert.equal(framePackets(ws).length, 1, 'AR loss emits only its neutral handshake frame');
    assert.ok(ws.sent.some((m) => m.type === 'disconnect'), 'AR loss still sends the disconnect marker');
    await flushMicrotasks();
    assert.equal(framePackets(ws).length, 1, 'microtask stays silent after AR loss');
  }

  // 18) onclose / onerror: pending cancelled, microtask no-ops.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 19000);
    ws.onclose({ code: 1001 });
    assert.equal(manager._pendingFrameSend, null, 'onclose cancels the pending frame');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 0, 'microtask stays silent after onclose');
  }
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 19001);
    ws.onerror(new Error('boom'));
    assert.equal(manager._pendingFrameSend, null, 'onerror cancels the pending frame');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 0, 'microtask stays silent after onerror');
  }

  // 19) Socket-closed flush drops the pending frame (no packet, no replay).
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    ws.readyState = FakeWebSocket.CLOSED;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 20000);
    manager.updateControllerData('right', [0, 1, 0], ID, 0, false, {}, 20001);
    assert.equal(ws.sent.length, 0, 'flush on a closed socket sends nothing');
    await flushMicrotasks();
    assert.equal(ws.sent.length, 0, 'closed-socket fallback drops silently');
    assert.equal(manager._pendingFrameSend, null);
  }

  // 20) Suppressed (input-suspended) updates still flow, coalesced, as neutral.
  {
    const { manager } = makeManager();
    const ws = await connectManager(manager);
    ws.sent.length = 0;
    manager.controllerInputSuppressed = true;
    manager.updateControllerData('left', [5, 5, 5], ID, 0.9, true, {}, 21000);
    manager.updateControllerData('right', [6, 6, 6], ID, -0.9, true, {}, 21000);
    assert.equal(framePackets(ws).length, 1, 'suppressed same-frame hands send one neutral packet');
    assert.deepEqual(ws.sent[0].left.pos, [0, 0, 0], 'suppressed cache stays neutral');
    assert.deepEqual(ws.sent[0].right.pos, [0, 0, 0]);
    assert.equal(ws.sent[0].left.trigger, 0.5, 'gripper hold-neutral preserved');
    assert.equal(ws.sent[0].left.enabled, false);
    await flushMicrotasks();
    assert.equal(framePackets(ws).length, 1);
    manager.controllerInputSuppressed = false;
  }

  // 21) Probe path bypasses coalescing: pending + sequence untouched.
  {
    const { manager, window } = makeManager();
    const ws = await connectManager(manager);
    window.telerobotConfig.d1bDiagnosticsEnabled = true;
    manager._d1bEnabled = true;
    ws.sent.length = 0;
    const seqBase = manager.controllerSequence;
    manager.updateControllerData('left', [1, 0, 0], ID, 0, true, {}, 22000);
    const pendingBefore = manager._pendingFrameSend;
    assert.ok(pendingBefore, 'frame pending before the probe');
    assert.equal(manager._d3SendProbe(), true, 'probe sends while enabled');
    assert.equal(manager._pendingFrameSend, pendingBefore, 'probe must not intercept the pending frame');
    assert.equal(manager.controllerSequence, seqBase, 'probe must not touch controllerSequence');
    await flushMicrotasks();
    assert.equal(framePackets(ws).length, 1, 'pending frame still emits exactly once after the probe');
    const probes = ws.sent.filter((m) => m && m.type === 'd3_probe');
    assert.equal(probes.length, 1, 'probe travels as d3_probe, never a FramePacket');
    assert.deepEqual(Object.keys(probes[0]).sort(), ['probe_id', 't1_perf_ms', 'type']);
    manager._d1bEnabled = false;
  }

  // ---- Phase 2: production path — REAL controller-axes + REAL bindings
  // resolver + REAL manager, driven with finite A-Frame frame tokens (D3C
  // step 2). Reuses the B7/B62 harness pattern (vm + THREE/A-Frame stubs)
  // instead of a heavy new harness; the mutable fake clock drives
  // performance.now() exactly as live frames would. Covers: right-only and
  // left-only single-hand frames, left object3D absent, untracked-but-present
  // neutral left, delayed/asymmetric hand ticks, disconnect / neutral
  // handshake / rearm / sequence-reset during a pending frame, grip
  // press/release, trigger, A/B, clutch release/re-engage, neutral release,
  // no lost/duplicated edges, grip-debounce wall-clock invariance across
  // 36/72/90/120 Hz-equivalent schedules, D3B capture schema validity, and
  // unchanged normal mode.
  {
    class V {
      constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
      copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
      clone() { return new V(this.x, this.y, this.z); }
      add(v) { this.x += v.x; this.y += v.y; this.z += v.z; return this; }
      sub(v) { this.x -= v.x; this.y -= v.y; this.z -= v.z; return this; }
      applyQuaternion(q) {
        const { x, y, z } = this;
        const qx = q.x, qy = q.y, qz = q.z, qw = q.w;
        const tx = 2 * (qy * z - qz * y);
        const ty = 2 * (qz * x - qx * z);
        const tz = 2 * (qx * y - qy * x);
        this.x = x + qw * tx + (qy * tz - qz * ty);
        this.y = y + qw * ty + (qz * tx - qx * tz);
        this.z = z + qw * tz + (qx * ty - qy * tx);
        return this;
      }
    }
    class Q {
      constructor(x = 0, y = 0, z = 0, w = 1) { this.x = x; this.y = y; this.z = z; this.w = w; }
      copy(q) { this.x = q.x; this.y = q.y; this.z = q.z; this.w = q.w; return this; }
      clone() { return new Q(this.x, this.y, this.z, this.w); }
      invert() { this.x *= -1; this.y *= -1; this.z *= -1; return this; }
      multiply(q) {
        const ax = this.x, ay = this.y, az = this.z, aw = this.w;
        const bx = q.x, by = q.y, bz = q.z, bw = q.w;
        this.x = aw * bx + ax * bw + ay * bz - az * by;
        this.y = aw * by - ax * bz + ay * bw + az * bx;
        this.z = aw * bz + ax * by - ay * bx + az * bw;
        this.w = aw * bw - ax * bx - ay * by - az * bz;
        return this;
      }
      setFromAxisAngle(axis, angle) {
        const s = Math.sin(angle / 2);
        this.x = axis.x * s; this.y = axis.y * s; this.z = axis.z * s;
        this.w = Math.cos(angle / 2);
        return this;
      }
    }
    class E {
      constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
      copy(v) { this.x = v.x; this.y = v.y; this.z = v.z; return this; }
    }
    // Values produced inside the vm context carry that realm's Array
    // prototype; cross it explicitly before any strict deepEqual.
    const plain = (value) => JSON.parse(JSON.stringify(value));
    let nowMs = 300000;
    let token = 300000;
    const windowListeners = new Map();
    const win2 = {
      location: { origin: 'http://localhost' },
      addEventListener: (name, callback) => {
        const callbacks = windowListeners.get(name) || [];
        callbacks.push(callback);
        windowListeners.set(name, callbacks);
      },
      removeEventListener: (name, callback) => {
        const callbacks = windowListeners.get(name) || [];
        windowListeners.set(name, callbacks.filter((item) => item !== callback));
      },
      localStorage: { getItem: () => null, setItem: () => {} },
      CustomEvent: class CustomEvent {
        constructor(type, options = {}) { this.type = type; this.detail = options.detail; }
      },
      telerobotConfig: { d1bDiagnosticsEnabled: false },
    };
    const compDefs = {};
    const ctx2 = vm.createContext({
      window: win2,
      WebSocket: FakeWebSocket,
      document: {
        querySelector() { return null; },
        querySelectorAll() { return []; },
        createElement() { return { setAttribute() {}, appendChild() {} }; },
      },
      performance: { now: () => nowMs },
      console,
      setTimeout,
      clearTimeout,
      setInterval,
      clearInterval,
      queueMicrotask,
      Map,
      Set,
      URL,
      Blob,
      fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
      CustomEvent: win2.CustomEvent,
      THREE: {
        Vector3: V, Quaternion: Q, Euler: E,
        MathUtils: { radToDeg: (v) => (v * 180) / Math.PI },
      },
      AFRAME: {
        utils: {},
        registerComponent: (name, definition) => { compDefs[name] = definition; },
      },
    });
    // Load order matches index.html: manager, then bindings, then the component.
    vm.runInContext(managerSource, ctx2, { filename: 'websocket-manager.js' });
    vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/bindings.js', 'utf8'), ctx2,
      { filename: 'bindings.js' });
    vm.runInContext(controllerAxesSource, ctx2, { filename: 'controller-axes.js' });
    const cm = win2.webSocketManager;
    assert.ok(cm && typeof cm.updateControllerData === 'function',
      'P: component world installs the real manager');
    allManagers.push(cm);
    const TelerobotBindings = vm.runInContext('globalThis.TelerobotBindings', ctx2);
    assert.ok(TelerobotBindings && typeof TelerobotBindings.createResolver === 'function',
      'P: component world installs the real bindings module');
    const cdef = compDefs['controller-axes'];
    assert.ok(cdef && typeof cdef.tick === 'function', 'P: real controller-axes registers');

    let ws = await connectManager(cm);
    ws.sent.length = 0;
    // Pin Standard explicitly (authoritative runtime-settings event, as the
    // backend would deliver it) so trigger/A/B read their production map.
    ws.onmessage({ data: JSON.stringify({ type: 'runtime_settings_state', natural_wrist_arc: 'Off', control_scheme: 'Standard' }) });

    const btn = (pressed, value) => ({ pressed: !!pressed, touched: false, value });
    function makeHand(hand) {
      const pad = { present: true, trigger: 0, grip: false, stick: false, a: false, b: false };
      const el = {
        id: `${hand}-hand`,
        object3D: {
          visible: true,
          position: new V(),
          quaternion: new Q(),
          rotation: new E(),
          getWorldPosition(t) { return t.copy(this.position); },
          getWorldQuaternion(t) { return t.copy(this.quaternion); },
        },
        components: {},
        getAttribute: () => undefined,
        addEventListener() {},
        removeEventListener() {},
        appendChild() {},
      };
      const inst = Object.assign(Object.create(cdef), {
        el,
        hand,
        data: {
          arrowLength: 0.05, arrowRadius: 0.001, coneLength: 0.02, coneRadius: 0.008,
          offset: { x: 0, y: 0, z: 0 }, showPosition: true, showRotation: false,
        },
      });
      el.components['tracked-controls'] = {
        get gamepad() {
          if (!pad.present) return null;
          return {
            buttons: [
              btn(pad.trigger > 0, pad.trigger),
              btn(pad.grip, pad.grip ? 1 : 0),
              btn(false, 0),
              btn(pad.stick, pad.stick ? 1 : 0),
              btn(pad.a, pad.a ? 1 : 0),
              btn(pad.b, pad.b ? 1 : 0),
            ],
            axes: [0, 0, 0, 0],
          };
        },
      };
      el.components['controller-axes'] = inst;
      cdef.init.call(inst);
      cdef.onControllerConnected.call(inst);
      inst.__pad = pad;
      return inst;
    }
    const left = makeHand('left');
    const right = makeHand('right');
    assert.ok(right.controlResolver && left.controlResolver,
      'P: REAL init wires a binding resolver per component');
    const frames = () => framePackets(ws);
    const auxKind = () => ws.sent.filter((m) => m && typeof m.type === 'string');
    const nextToken = (dtMs) => { token += dtMs; nowMs = token; return token; };
    const tickBoth = (dtMs = 16) => {
      const t = nextToken(dtMs);
      cdef.tick.call(left, t, dtMs);
      cdef.tick.call(right, t, dtMs);
      return t;
    };
    const setPose = (inst, p) => { inst.el.object3D.position.copy(new V(p[0], p[1], p[2])); };
    // Fresh-engage latch: the resolver requires one released sample before
    // the first engage; tick neutral frames exactly as live frames would.
    tickBoth(); tickBoth();
    assert.equal(right.isGrabbing, false, 'P: settle frames stay disengaged');
    ws.sent.length = 0;

    // P1: right-only production tick — silence, then exactly one packet via
    // the microtask fallback (single-hand frame coverage).
    {
      const seqBase = cm.controllerSequence;
      const t = nextToken(16);
      cdef.tick.call(right, t, 16);
      assert.equal(frames().length, 0, 'P1: single-hand frame waits for the fallback');
      assert.ok(cm._pendingFrameSend, 'P1: single hand arms a pending frame');
      await flushMicrotasks();
      assert.equal(frames().length, 1, 'P1: fallback emits the lone hand once');
      assert.equal(frames()[0].sequence, seqBase, 'P1: sequence +1 per emitted packet');
      assert.deepEqual(Object.keys(frames()[0]).sort(), ['action', 'left', 'right', 'sequence']);
      assert.deepEqual(plain(frames()[0].right.pos), [0, 0, 0], 'P1: neutral right cache flows');
      assert.equal(frames()[0].right.enabled, false, 'P1: neutral frame stays disabled');
      await flushMicrotasks();
      assert.equal(frames().length, 1, 'P1: no duplicate after the fallback');
      assert.equal(cm._pendingFrameSend, null, 'P1: fallback clears pending');
    }

    // P2: left-only production tick — the mirror single-hand frame.
    {
      ws.sent.length = 0;
      const seqBase = cm.controllerSequence;
      const t = nextToken(16);
      cdef.tick.call(left, t, 16);
      assert.equal(frames().length, 0, 'P2: single-hand frame waits for the fallback');
      await flushMicrotasks();
      assert.equal(frames().length, 1, 'P2: fallback emits the lone left hand once');
      assert.equal(frames()[0].sequence, seqBase, 'P2: sequence +1 per emitted packet');
      assert.deepEqual(plain(frames()[0].left.pos), [0, 0, 0], 'P2: neutral left cache flows');
      await flushMicrotasks();
      assert.equal(frames().length, 1, 'P2: no duplicate after the fallback');
    }

    // P3: left object3D absent — the degraded path force-releases without a
    // sample, so the live right hand still yields exactly one packet/frame.
    {
      ws.sent.length = 0;
      const saved = left.el.object3D;
      const seqBase = cm.controllerSequence;
      left.el.object3D = null;
      const t = nextToken(16);
      cdef.tick.call(left, t, 16); // degraded path: release, no update, no throw
      cdef.tick.call(right, t, 16); // single live hand arms the pending frame
      assert.equal(frames().length, 0, 'P3: degraded frame waits for the fallback');
      await flushMicrotasks();
      assert.equal(frames().length, 1, 'P3: exactly one packet per frame with a hand absent');
      assert.equal(frames()[0].sequence, seqBase, 'P3: sequence +1 per emitted packet');
      assert.deepEqual(plain(frames()[0].right.pos), [0, 0, 0], 'P3: live right hand flows');
      assert.deepEqual(plain(frames()[0].left.pos), [0, 0, 0], 'P3: absent left holds its neutral cache');
      left.el.object3D = saved;
      tickBoth(); // recovery tick flows synchronously again
      await flushMicrotasks();
      assert.equal(cm._pendingFrameSend, null, 'P3: no pending leaks after recovery');
      assert.equal(left.isGrabbing, false, 'P3: absent hand stays disengaged');
    }

    // P4: untracked-but-present neutral left — the object3D is alive but the
    // live gamepad is gone, so the left cache transmits neutral and the frame
    // still coalesces to one packet.
    {
      ws.sent.length = 0;
      const seqBase = cm.controllerSequence;
      left.__pad.present = false;
      tickBoth();
      assert.equal(frames().length, 1, 'P4: gamepad-less frame still coalesces to one packet');
      assert.equal(frames()[0].sequence, seqBase, 'P4: sequence +1 per emitted packet');
      assert.deepEqual(plain(frames()[0].left.pos), [0, 0, 0], 'P4: gamepad-less left transmits neutral');
      assert.equal(frames()[0].left.enabled, false, 'P4: gamepad-less left stays disabled');
      assert.equal(left.gripPressed, false, 'P4: lost gamepad clears the event state immediately');
      left.__pad.present = true;
      await flushMicrotasks();
      assert.equal(cm._pendingFrameSend, null, 'P4: no pending leaks');
    }

    // P5: delayed/asymmetric hand ticks — the right hand arrives a frame late
    // on a new token: the leftover left-only frame flushes synchronously,
    // then the late frame emits via its own fallback. No loss, no duplicates.
    {
      ws.sent.length = 0;
      const seqBase = cm.controllerSequence;
      const t1 = nextToken(16);
      cdef.tick.call(left, t1, 16);
      assert.equal(frames().length, 0, 'P5: first hand of a frame waits');
      const t2 = nextToken(16);
      cdef.tick.call(right, t2, 16);
      assert.equal(frames().length, 1, 'P5: late hand flushes the leftover frame synchronously');
      assert.equal(frames()[0].sequence, seqBase, 'P5: sequence stays +1 per packet');
      await flushMicrotasks();
      assert.equal(frames().length, 2, 'P5: the late frame then emits via its own fallback');
      assert.equal(frames()[1].sequence, seqBase + 1, 'P5: sequence stays +1 per packet');
      await flushMicrotasks();
      assert.equal(frames().length, 2, 'P5: no duplicates after both fallbacks');
    }

    // P6: disconnect during a pending frame — the pending send is cancelled,
    // only the lifecycle marker flows, and reconnect yields a fresh handshake.
    {
      ws.sent.length = 0;
      const t = nextToken(16);
      cdef.tick.call(left, t, 16);
      assert.ok(cm._pendingFrameSend, 'P6: pending armed before the drop');
      cm.disconnect();
      assert.equal(cm._pendingFrameSend, null, 'P6: disconnect cancels the pending frame');
      assert.equal(frames().length, 0, 'P6: disconnect sends no FramePacket');
      await flushMicrotasks();
      assert.equal(frames().length, 0, 'P6: microtask stays silent after disconnect');
      ws = await connectManager(cm);
      assert.equal(framePackets(ws).length, 1, 'P6: only the fresh handshake flows after reconnect');
      assert.equal(framePackets(ws)[0].sequence, 0, 'P6: handshake resets the sequence');
      ws.sent.length = 0;
    }

    // P7: neutral handshake during a pending frame — one neutral packet with
    // a sequence reset (the sequence-reset case), then silence.
    {
      const t = nextToken(16);
      cdef.tick.call(left, t, 16);
      cm.sendNeutralControllerHandshake();
      assert.equal(frames().length, 1, 'P7: handshake emits one neutral packet');
      assert.equal(frames()[0].sequence, 0, 'P7: handshake resets the sequence');
      assert.deepEqual(plain(frames()[0].left.pos), [0, 0, 0], 'P7: handshake neutralizes the cache');
      assert.equal(cm._pendingFrameSend, null, 'P7: handshake cancels the pending frame');
      await flushMicrotasks();
      assert.equal(frames().length, 1, 'P7: no stale packet after the handshake');
      ws.sent.length = 0;
    }

    // P8: rearm during a pending frame — the rearm handshake preserves the
    // sequence namespace and the fallback stays silent.
    {
      tickBoth(); // advance the sequence namespace past zero
      const seqBase = cm.controllerSequence;
      ws.sent.length = 0;
      const t = nextToken(16);
      cdef.tick.call(left, t, 16);
      ws.onmessage({ data: JSON.stringify({ type: 'controller_rearm_required' }) });
      assert.equal(frames().length, 1, 'P8: rearm emits its neutral handshake');
      assert.equal(frames()[0].sequence, seqBase, 'P8: rearm preserves the sequence namespace');
      await flushMicrotasks();
      assert.equal(frames().length, 1, 'P8: no stale packet after rearm');
      ws.sent.length = 0;
    }

    // P9: grip press/release edges through the production tick path — the
    // latched edge appears in the next packet, the release by the next render
    // task, with no lost or duplicated frames.
    {
      cdef.onGripDown.call(right);
      tickBoth();
      assert.equal(frames().length, 1, 'P9: engage tick emits exactly one packet');
      const engage = frames().at(-1);
      assert.equal(engage.right.enabled, true, 'P9: press engages by the next packet');
      assert.deepEqual(plain(engage.right.pos), [0, 0, 0], 'P9: fresh latch is exactly zero');
      setPose(right, [0.01, 0, 0]);
      tickBoth();
      const motion = frames().at(-1);
      assert.equal(frames().length, 2, 'P9: motion tick emits exactly one packet');
      assert.equal(motion.right.enabled, true, 'P9: motion frame stays engaged');
      const motionPos = plain(motion.right.pos);
      assert.ok(Math.abs(motionPos[0] - 0.01) < 1e-9 && Math.abs(motionPos[1]) < 1e-9 && Math.abs(motionPos[2]) < 1e-9,
        `P9: motion relative to the latch (${JSON.stringify(motionPos)})`);
      cdef.onGripUp.call(right);
      tickBoth();
      const release = frames().at(-1);
      assert.equal(frames().length, 3, 'P9: release tick emits exactly one packet');
      assert.equal(release.right.enabled, false, 'P9: release reaches the server by the next render task');
      assert.deepEqual(plain(release.right.pos), [0, 0, 0], 'P9: release frame is neutral');
      setPose(right, [0, 0, 0]);
      assert.equal(auxKind().length, 0, 'P9: short grip emits no auxiliary messages');
    }

    // P10: trigger analog and A/B edges ride the polled production path into
    // the very next packet — press and release both visible exactly once.
    {
      ws.sent.length = 0;
      right.__pad.trigger = 0.7;
      right.__pad.a = true;
      right.__pad.b = true;
      tickBoth();
      assert.equal(frames().length, 1, 'P10: input tick emits exactly one packet');
      const pressed = frames().at(-1);
      assert.equal(pressed.right.trigger, 0.7, 'P10: trigger analog reaches the next packet');
      assert.equal(pressed.right.buttonA, true, 'P10: A edge latched into the next packet');
      assert.equal(pressed.right.buttonB, true, 'P10: B edge latched into the next packet');
      right.__pad.trigger = 0;
      right.__pad.a = false;
      right.__pad.b = false;
      tickBoth();
      assert.equal(frames().length, 2, 'P10: release tick emits exactly one packet');
      const released = frames().at(-1);
      assert.equal(released.right.trigger, 0, 'P10: trigger release reaches the next packet');
      assert.equal(released.right.buttonA, false, 'P10: A release is not lost');
      assert.equal(released.right.buttonB, false, 'P10: B release is not lost');
    }

    // P11: clutch release/re-engage — release transmits neutral disabled,
    // re-engage relatches exactly at the current pose (zero-delta frame).
    {
      ws.sent.length = 0;
      cdef.onGripDown.call(right);
      tickBoth();
      setPose(right, [0.02, 0, 0]);
      tickBoth();
      const motion = frames().at(-1);
      assert.equal(motion.right.enabled, true, 'P11: engaged motion frame');
      assert.ok(Math.abs(plain(motion.right.pos)[0] - 0.02) < 1e-9, 'P11: motion relative to the latch');
      cdef.onGripUp.call(right);
      tickBoth();
      const neutral = frames().at(-1);
      assert.equal(neutral.right.enabled, false, 'P11: clutch release disables by the next packet');
      assert.deepEqual(plain(neutral.right.pos), [0, 0, 0], 'P11: release transmits neutral');
      cdef.onGripDown.call(right);
      tickBoth();
      const relatch = frames().at(-1);
      assert.equal(relatch.right.enabled, true, 'P11: re-engage resumes by the next packet');
      assert.deepEqual(plain(relatch.right.pos), [0, 0, 0], 'P11: re-engage relatches exactly at the current pose');
      cdef.onGripUp.call(right);
      tickBoth();
      setPose(right, [0, 0, 0]);
      assert.equal(auxKind().length, 0, 'P11: short grips emit no auxiliary messages');
    }

    // P12: grip debounce trips after the same 139 ms wall-clock at 36, 72,
    // 90 and 120 Hz-equivalent poll schedules (fake clock driven per tick).
    for (const { label, dtMs } of [
      { label: '36Hz', dtMs: 1000 / 36 },
      { label: '72Hz', dtMs: 1000 / 72 },
      { label: '90Hz', dtMs: 1000 / 90 },
      { label: '120Hz', dtMs: 1000 / 120 },
    ]) {
      right.__pad.grip = true; // agreeing poll for the fresh engage
      cdef.onGripUp.call(right);
      tickBoth();
      cdef.onGripDown.call(right);
      tickBoth();
      assert.equal(right.isGrabbing, true, `P12/${label}: engaged before the sweep`);
      right.__pad.grip = false; // dropped gripup: the poll disagrees from here
      const sweepStart = nowMs;
      let polls = 0;
      while (right.gripPressed && polls < 200) {
        const t = nextToken(dtMs);
        cdef.tick.call(right, t, dtMs);
        polls += 1;
      }
      // The window opens at the first disagreeing poll (one step after the
      // sweep start), so the trip lands on poll ceil(139/dt)+1 with the
      // window in [139, 139+dt).
      const elapsed = nowMs - sweepStart - dtMs;
      assert.equal(right.gripPressed, false, `P12/${label}: debounce trips`);
      assert.equal(right.isGrabbing, false, `P12/${label}: falling edge emitted`);
      assert.equal(polls, Math.ceil(139 / dtMs - 1e-9) + 1,
        `P12/${label}: trip poll is wall-clock determined (got ${polls})`);
      assert.ok(elapsed >= 139, `P12/${label}: trip at >= 139 ms (got ${elapsed})`);
      assert.ok(elapsed < 139 + dtMs + 1e-6,
        `P12/${label}: trip in the first poll at/after 139 ms (got ${elapsed})`);
      await flushMicrotasks();
      assert.equal(cm._pendingFrameSend, null, `P12/${label}: no pending leaks`);
    }
    console.log('D3C P12: grip debounce trips at the same 139 ms wall-clock at 36/72/90/120 Hz');

    // P13: grip-release wall-clock gate spans the same 139 ms at any poll
    // rate — twenty disagreeing polls inside 100 ms stay engaged (no count
    // trips early) while polls spanning 150 ms release, with FramePackets
    // flowing throughout both ways.
    {
      ws.sent.length = 0;
      const auxBase = auxKind().length;
      right.__pad.grip = true; // agreeing poll for the fresh engage
      cdef.onGripUp.call(right);
      tickBoth();
      cdef.onGripDown.call(right);
      tickBoth();
      assert.equal(right.isGrabbing, true, 'P13: engaged before the fast sweep');
      right.__pad.grip = false; // dropped gripup: the poll disagrees from here
      for (let i = 0; i < 20; i += 1) {
        const t = nextToken(5); // 20 x 5 ms = 100 ms < 139 ms despite 20 polls
        cdef.tick.call(right, t, 5);
      }
      assert.equal(right.isGrabbing, true, 'P13: twenty polls inside 100 ms stay engaged');
      assert.equal(auxKind().length - auxBase, 0, 'P13: fast sweep emits no auxiliary messages');
      await flushMicrotasks();
      assert.ok(frames().length >= 20, 'P13: FramePackets still flow for fast grips');
      for (let i = 0; i < 3; i += 1) {
        const t = nextToken(50); // 3 x 50 ms = 150 ms >= 139 ms with only 3 polls
        cdef.tick.call(right, t, 50);
      }
      assert.equal(right.isGrabbing, false, 'P13: polls spanning 150 ms release');
      assert.equal(right.gripPressed, false, 'P13: release clears the event state');
      await flushMicrotasks();
      assert.equal(cm._pendingFrameSend, null, 'P13: no pending leaks');
    }
    console.log('D3C P13: grip-release gate spans the same 139 ms wall-clock (count-independent both ways)');

    // P14: D3B capture schema stays valid on the production path, and normal
    // mode (capture stopped) is unchanged: packets keep the exact FramePacket
    // keys while records and admission rings stay frozen.
    {
      win2.telerobotConfig.d1bDiagnosticsEnabled = true;
      cm._installD1bDiagnostics();
      win2.__telerobotD1B.start();
      assert.equal(win2.__telerobotD1B.count(), 0, 'P14: start clears records');
      const admittedBaseL = cm._d3Admitted.left.length;
      const admittedBaseR = cm._d3Admitted.right.length;
      ws.sent.length = 0;
      tickBoth(); tickBoth(); tickBoth();
      assert.equal(win2.__telerobotD1B.count(), 3, 'P14: one D1 record per coalesced send');
      for (const record of win2.__telerobotD1B.snapshot()) {
        assert.ok('d3_frame_id' in record && 'd3_same_frame' in record,
          'P14: records carry the additive d3 fields');
      }
      assert.equal(cm._d3Admitted.left.length - admittedBaseL, 3, 'P14: admitted left grows per frame');
      assert.equal(cm._d3Admitted.right.length - admittedBaseR, 3, 'P14: admitted right grows per frame');
      assert.equal(frames().length, 3, 'P14: production packets flow during capture');
      for (const packet of frames()) {
        assert.deepEqual(Object.keys(packet).sort(), ['action', 'left', 'right', 'sequence']);
      }
      const stoppedCount = win2.__telerobotD1B.stop();
      assert.equal(stoppedCount, 3, 'P14: stop reports the record count');
      const admittedFrozenL = cm._d3Admitted.left.length;
      const admittedFrozenR = cm._d3Admitted.right.length;
      tickBoth(); tickBoth();
      assert.equal(win2.__telerobotD1B.count(), stoppedCount, 'P14: normal mode records nothing');
      assert.equal(cm._d3Admitted.left.length, admittedFrozenL, 'P14: normal mode admits nothing (left)');
      assert.equal(cm._d3Admitted.right.length, admittedFrozenR, 'P14: normal mode admits nothing (right)');
      assert.equal(frames().length, 5, 'P14: normal-mode packets keep the exact FramePacket keys');
      for (const packet of frames().slice(3)) {
        assert.deepEqual(Object.keys(packet).sort(), ['action', 'left', 'right', 'sequence']);
      }
    }
    console.log('D3C phase 2: production-path coalescing, edges, 139 ms invariance, capture schema, normal mode');
  }

  // connect() starts the 1 s dataset-state poller on the real timer queue;
  // stop every manager's timers so the process exits cleanly.
  for (const owned of allManagers) {
    try { owned._stopDatasetStatePolling(); } catch (_) {}
    try { owned._d3StopProbes(); } catch (_) {}
  }

  console.log('D3C frame coalescing: manager-level combine + cancel paths verified, wire shape preserved');
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
