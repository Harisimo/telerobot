/* B6.5 Node probe: drive the REAL controller-axes.js computeGrabDelta from JSON.
 *
 * Research-only artifact (no hardware, no production edits). Loads
 * src/telerobot/web_ui/js/components/controller-axes.js exactly the way
 * tests/test_b62_browser_pivot_path.js does (node:vm + accurate minimal
 * THREE stubs + AFRAME registerComponent stub), then evaluates a list of
 * pose/mode cases through the REAL computeGrabDelta and dumps JSON results.
 *
 * Usage:
 *   node scripts/research/b65_pivot_probe.js <cases.json> <results.json>
 *
 * cases.json: [{position:[x,y,z], quaternion:[x,y,z,w],
 *               grabStartPosition:[x,y,z], grabStartQuaternion:[x,y,z,w],
 *               grabYaw:[x,y,z,w], pivotOffset:[x,y,z] | null, mode:string|null}]
 *   mode null  -> the `mode` key is omitted, exercising the JS default
 *                 (undefined defaults to "Full" when an offset is present).
 * results.json: {results: [[x,y,z], ...]}
 */
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// ---- Accurate minimal THREE stubs (copied from test_b62_browser_pivot_path.js) ----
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

const sandboxWindow = {
  location: { origin: 'https://localhost' },
  addEventListener: () => {},
  removeEventListener: () => {},
};
const context = vm.createContext({
  window: sandboxWindow,
  WebSocket: class WebSocket {},
  performance: { now: () => 0 },
  setInterval: () => 0,
  clearInterval: () => {},
  setTimeout: () => 0,
  clearTimeout: () => {},
  CustomEvent: class CustomEvent {
    constructor(type, init) { this.type = type; this.detail = init && init.detail; }
  },
  URL,
  console,
  document: { createElement: () => ({ setAttribute: () => {}, appendChild: () => {} }) },
  THREE: {
    Vector3: V, Quaternion: Q, Euler: E,
    MathUtils: { radToDeg: (v) => (v * 180) / Math.PI },
  },
  AFRAME: {
    utils: { throttleTick: (fn) => fn },
    registerComponent: (name, definition) => { context.componentDefinitions[name] = definition; },
  },
  componentDefinitions: {},
});

// Resolve the repo root from this script's location (scripts/research/).
const repoRoot = path.resolve(__dirname, '..', '..');
vm.runInContext(
  fs.readFileSync(path.join(repoRoot, 'src', 'telerobot', 'web_ui', 'js', 'components', 'controller-axes.js'), 'utf8'),
  context,
  { filename: 'controller-axes.js' },
);

// Plain-JSON entry point: build V/Q instances inside the vm context so the
// REAL helper sees exactly the shapes the production tick() passes.
vm.runInContext(`
  function __probe_compute(c) {
    const args = {
      position: new THREE.Vector3(c.position[0], c.position[1], c.position[2]),
      quaternion: new THREE.Quaternion(c.quaternion[0], c.quaternion[1], c.quaternion[2], c.quaternion[3]),
      grabStartPosition: new THREE.Vector3(
        c.grabStartPosition[0], c.grabStartPosition[1], c.grabStartPosition[2]),
      grabStartQuaternion: new THREE.Quaternion(
        c.grabStartQuaternion[0], c.grabStartQuaternion[1],
        c.grabStartQuaternion[2], c.grabStartQuaternion[3]),
      grabYawQuaternion: new THREE.Quaternion(
        c.grabYaw[0], c.grabYaw[1], c.grabYaw[2], c.grabYaw[3]),
      pivotOffset: c.pivotOffset === null || c.pivotOffset === undefined
        ? null
        : [c.pivotOffset[0], c.pivotOffset[1], c.pivotOffset[2]],
    };
    if (c.mode !== null && c.mode !== undefined) args.mode = c.mode;
    return computeGrabDelta(args);
  }
`, context);

function main() {
  const [casesPath, outPath] = process.argv.slice(2);
  if (!casesPath || !outPath) {
    console.error('usage: node b65_pivot_probe.js <cases.json> <results.json>');
    process.exit(2);
  }
  const cases = JSON.parse(fs.readFileSync(casesPath, 'utf8'));
  const results = cases.map((c, i) => {
    const out = vm.runInContext(
      `__probe_compute(${JSON.stringify(c)})`, context, { filename: `case-${i}` });
    return [out[0], out[1], out[2]];
  });
  fs.writeFileSync(outPath, JSON.stringify({ results }, null, 1));
  console.log(`b65 probe: ${cases.length} cases -> ${outPath}`);
}

main();
