/* B6.1 regression: never sample a retained disconnected/hidden Object3D pose. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const definition = {};
class FakeVector3 { constructor() { this.x = 0; this.y = 0; this.z = 0; } }
class FakeQuaternion { constructor() { this.x = 0; this.y = 0; this.z = 0; this.w = 1; } }
const context = vm.createContext({
  AFRAME: { registerComponent: (name, component) => { definition[name] = component; } },
  window: { webSocketManager: {} },
  THREE: { Vector3: FakeVector3, Quaternion: FakeQuaternion },
  console,
});
vm.runInContext(fs.readFileSync('src/telerobot/web_ui/js/components/controller-axes.js', 'utf8'), context);
const component = definition['controller-axes'];
const position = { x: 1, y: 2, z: 3, clone() { return { ...this, clone: this.clone }; } };
const quaternion = { x: 0, y: 0, z: 0, w: 1, clone() { return { ...this, clone: this.clone }; } };
const el = {
  id: 'right-hand',
  object3D: {
    position, quaternion, visible: true,
    // Simulate a non-identity transformed parent/rig. The local pose remains
    // the teleop input while the visual guide must use this world pose.
    getWorldPosition(target) { target.x = 101; target.y = 202; target.z = 303; },
    getWorldQuaternion(target) { target.x = 0.1; target.y = 0.2; target.z = 0.3; target.w = 0.9; },
  },
  components: {},
  getAttribute: () => undefined,
  addEventListener() {},
  removeEventListener() {},
};
const instance = Object.assign(Object.create(component), { el, controllerTracked: true, hand: 'right' });
const first = instance.getRawTrackedPose();
assert.deepEqual([first.position.x, first.position.y, first.position.z], [1, 2, 3]);
assert.notEqual(first.position, position, 'capture clones the raw pose');
const world = instance.getWorldTrackedPose(first);
assert.deepEqual([world.position.x, world.position.y, world.position.z], [101, 202, 303],
  'visual pose uses world coordinates under a transformed parent');
assert.deepEqual([world.quaternion.x, world.quaternion.y, world.quaternion.z, world.quaternion.w], [0.1, 0.2, 0.3, 0.9]);
assert.deepEqual([first.position.x, first.position.y, first.position.z], [1, 2, 3],
  'teleop raw pose remains local and unchanged');
instance.controllerTracked = false;
assert.equal(instance.getRawTrackedPose(), null, 'disconnected controller cannot feed retained pose');
instance.controllerTracked = true;
el.object3D.visible = false;
assert.equal(instance.getRawTrackedPose(), null, 'hidden controller cannot feed retained pose');
// Disconnect clears tracking state directly (no legacy calibration abort:
// the component owns no capture handle anymore).
el.object3D.visible = true;
instance.onControllerDisconnected();
assert.equal(instance.controllerTracked, false, 'disconnect clears tracking');
assert.equal(instance.getRawTrackedPose(), null, 'cleared tracking feeds no pose');
console.log('B6.1 controller tracking validity passed');
