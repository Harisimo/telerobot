// edit_guard.js -- universal desktop-dashboard edit ownership.
//
// TWO layers in one ES module:
//
// (a) PURE core (createEditGuard): no DOM access, keyed by element object so
//     it is unit-testable under node with plain fake objects such as
//     { id, type, value, checked }. Tracks three phases per element:
//       CLEAN   - periodic snapshots may write the control.
//       DIRTY   - the user edited; snapshots must not overwrite.
//       PENDING - a save was admitted (HTTP 202); snapshots must not
//               overwrite until a NEWER snapshot confirms the values.
//
// (b) DOM adapter (applyServerControl / readControlValue): thin helpers that
//     consult the core before touching real controls.
//
// Backend facts this design relies on:
//   POST admission (202) only queues the command; the supervisor applies it
//   on its owner thread up to ~1 poll cycle later and bumps
//   snapshot.revision only then. Confirmation of a save is therefore a
//   snapshot with revision > submitRevision whose values match the LATEST
//   local user value for every submitted element.

export function createEditGuard({ pendingTimeoutMs = 20000, now = () => Date.now() } = {}) {
  let editCount = 0;
  let nextGroupId = 1;
  const records = new Map();
  const groups = new Map();

  function readValue(el) {
    if (el && el.type === "checkbox") return Boolean(el.checked);
    if (el && el.type === "number") return Number(el ? el.value : "");
    if (!el || el.value === null || el.value === undefined) return "";
    return String(el.value);
  }

  function valuesEqual(expected, snapshotValue, el) {
    if (el && el.type === "checkbox") return Boolean(snapshotValue) === Boolean(expected);
    if (el && el.type === "number") {
      const left = Number(expected);
      const right = Number(snapshotValue);
      if (Number.isNaN(left) && Number.isNaN(right)) return true;
      return left === right;
    }
    const left = expected === null || expected === undefined ? "" : String(expected);
    const right = snapshotValue === null || snapshotValue === undefined ? "" : String(snapshotValue);
    return left === right;
  }

  function recordFor(el) {
    let record = records.get(el);
    if (!record) {
      record = { phase: "clean", hasLatest: false, latest: undefined, groupId: 0 };
      records.set(el, record);
    }
    return record;
  }

  function detachFromGroups(els) {
    const touched = new Set();
    for (const el of els) {
      const record = records.get(el);
      if (record && record.groupId) touched.add(record.groupId);
    }
    for (const id of touched) {
      const group = groups.get(id);
      if (!group) continue;
      group.elements = group.elements.filter((el) => !els.includes(el));
      for (const el of els) {
        const record = records.get(el);
        if (record && record.groupId === id) record.groupId = 0;
      }
      if (group.elements.length === 0) groups.delete(id);
    }
  }

  function settleGroup(group, confirmed, snapshotRevision) {
    for (const el of group.elements) {
      const record = recordFor(el);
      record.phase = "clean";
      record.hasLatest = false;
      record.latest = undefined;
      record.groupId = 0;
    }
    if (confirmed) group.confirmRevision = snapshotRevision;
    groups.delete(group.id);
  }

  // Newest local interaction always wins and always bumps the generation.
  // An edit to a PENDING element keeps the phase but stashes the latest user
  // value (latestUserValue), so the confirm check below compares against the
  // newest intent and a follow-up submit can send it (latest-wins).
  function noteUserEdit(el) {
    if (!el) return;
    editCount += 1;
    const record = recordFor(el);
    const current = readValue(el);
    if (record.phase === "pending" && record.groupId && groups.has(record.groupId)) {
      record.hasLatest = true;
      record.latest = current;
      return;
    }
    record.phase = "dirty";
    record.hasLatest = true;
    record.latest = current;
    record.groupId = 0;
  }

  // Create (replacing any overlap) one pending group for a submitted panel.
  // valueMap is keyed by element id; submitRevision is state.revision read
  // just before the POST. Returns the group for callback attachment.
  function beginSubmit(elements, valueMap, currentSnapshotRevision) {
    const els = Array.from(new Set((elements || []).filter(Boolean)));
    detachFromGroups(els);
    const group = {
      id: nextGroupId++,
      elements: els,
      submittedValues: { ...(valueMap || {}) },
      submitRevision: currentSnapshotRevision,
      submittedAt: now(),
      retrigger: false,
      onConfirmed: null,
      onExpired: null,
      confirmRevision: 0,
    };
    groups.set(group.id, group);
    for (const el of els) {
      const record = recordFor(el);
      record.phase = "pending";
      record.hasLatest = false;
      record.latest = undefined;
      record.groupId = group.id;
    }
    return group;
  }

  // Render-time gate: DIRTY and PENDING elements keep their local value.
  // A pending group that outlives pendingTimeoutMs expires here as well as
  // in confirmPendingGroup, so a stuck save degrades to the server value.
  function renderDecision(el, serverValue, snapshotRevision) {
    const record = records.get(el);
    const phase = record ? record.phase : "clean";
    if (phase === "dirty") return { write: false, confirmed: false, expired: false };
    if (phase === "pending") {
      const group = record.groupId ? groups.get(record.groupId) : null;
      if (!group) {
        if (record) {
          record.phase = "clean";
          record.groupId = 0;
        }
        return { write: true, confirmed: false, expired: false };
      }
      if (now() - group.submittedAt > pendingTimeoutMs) {
        settleGroup(group, false, snapshotRevision);
        return { write: true, confirmed: false, expired: true };
      }
      return { write: false, confirmed: false, expired: false };
    }
    return { write: true, confirmed: false, expired: false };
  }

  // Bridge a save across the admission/apply gap. Confirms ONLY when the
  // snapshot is strictly newer (snapshotRevision > submitRevision) AND every
  // element reads back the LATEST user value (falling back to the submitted
  // value when the user did not touch the control after submitting).
  // A newer snapshot with different values keeps bridging until expiry, at
  // which point the authoritative server value wins (expired: true).
  function confirmPendingGroup(groupKey, snapshotValuesById, snapshotRevision) {
    if (snapshotRevision === undefined && groupKey !== null && typeof groupKey === "object" && typeof snapshotValuesById === "number") {
      snapshotRevision = snapshotValuesById;
      snapshotValuesById = groupKey;
      groupKey = null;
    }
    const values = snapshotValuesById || {};
    let targets;
    if (groupKey === null || groupKey === undefined) {
      targets = Array.from(groups.values());
    } else {
      const id = typeof groupKey === "object" && groupKey !== null ? groupKey.id : groupKey;
      const single = groups.get(id);
      targets = single ? [single] : [];
    }
    const confirmedGroups = [];
    const expiredGroups = [];
    for (const group of targets) {
      const matches = group.elements.every((el) => {
        const record = records.get(el);
        const key = el ? el.id : undefined;
        const expected = record && record.hasLatest
          ? record.latest
          : group.submittedValues[key];
        return valuesEqual(expected, values[key], el);
      });
      if (snapshotRevision > group.submitRevision && matches) {
        settleGroup(group, true, snapshotRevision);
        confirmedGroups.push(group);
      } else if (now() - group.submittedAt > pendingTimeoutMs) {
        settleGroup(group, false, snapshotRevision);
        expiredGroups.push(group);
      }
    }
    return {
      confirmed: confirmedGroups.length > 0,
      expired: expiredGroups.length > 0,
      confirmedGroups,
      expiredGroups,
    };
  }

  // A rejected POST must never clobber the edit: every element of the failed
  // submit returns to DIRTY with its current (user) value retained. Callers
  // must NOT re-render the panel from the last snapshot on failure.
  function noteSubmitFailed(elements) {
    const els = (elements || []).filter(Boolean);
    editCount += 1;
    const touched = new Set();
    for (const el of els) {
      const record = records.get(el);
      if (record && record.groupId) touched.add(record.groupId);
    }
    for (const id of touched) {
      const group = groups.get(id);
      if (!group) continue;
      for (const el of group.elements) {
        const record = recordFor(el);
        record.phase = "dirty";
        record.hasLatest = true;
        record.latest = readValue(el);
        record.groupId = 0;
      }
      groups.delete(id);
    }
    for (const el of els) {
      const record = recordFor(el);
      if (record.phase !== "dirty") {
        record.phase = "dirty";
        record.hasLatest = true;
        record.latest = readValue(el);
      }
      record.groupId = 0;
    }
  }

  function phaseOf(el) {
    const record = records.get(el);
    return record ? record.phase : "clean";
  }

  function groupFor(el) {
    const record = records.get(el);
    if (!record || !record.groupId) return null;
    return groups.get(record.groupId) || null;
  }

  function resetAll() {
    records.clear();
    groups.clear();
  }

  return {
    noteUserEdit,
    beginSubmit,
    renderDecision,
    confirmPendingGroup,
    noteSubmitFailed,
    phaseOf,
    groupFor,
    resetAll,
    editGeneration: () => editCount,
    get generation() {
      return editCount;
    },
  };
}

// Shared singleton: app.js (submits + delegated edits) and dashboard_view.js
// (render-time gating + confirm) import the same instance, so ownership state
// is consistent across the dashboard without threading it through state.
export const guard = createEditGuard();
const currentGuard = guard;

// DOM adapter: consult the core, then write by control type. Selects only
// take a server value that exists as an option (or the empty placeholder),
// mirroring the dashboard render behavior for unscopped snapshots.
export function applyServerControl(el, serverValue, snapshotRevision) {
  if (!el) return { write: false, confirmed: false, expired: false };
  const decision = currentGuard.renderDecision(el, serverValue, snapshotRevision);
  if (!decision.write || !el) return decision;
  if (el.type === "checkbox") {
    el.checked = Boolean(serverValue);
    return decision;
  }
  const next = serverValue === null || serverValue === undefined ? "" : String(serverValue);
  if (el.tagName === "SELECT" && el.options && el.options.length > 0) {
    let found = next === "";
    if (!found) {
      for (const option of el.options) {
        if (String(option.value) === next) {
          found = true;
          break;
        }
      }
    }
    if (!found) return decision;
  }
  el.value = next;
  return decision;
}

export function readControlValue(el) {
  if (el && el.type === "checkbox") return Boolean(el.checked);
  if (el && el.type === "number") return Number(el.value);
  if (!el || el.value === null || el.value === undefined) return "";
  return String(el.value);
}
