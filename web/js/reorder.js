// Saving the order of the program list (PUT /api/programs/order, SPEC §4.3).
//
// Optimistic: the new order shows at once (store.setOrderOverride) and stays while the request
// runs, whatever program.updated events or a resync bring meanwhile. Moves made while a save is in
// flight are coalesced: only the latest order is sent next, one request at a time, so the
// server can never apply an older order after a newer one. When the server confirms the last
// order its positions are stored and the override is dropped; when a save fails the override is
// dropped too, which rolls the list back to the last order the server confirmed.

import { api } from './api.js';
import { programList, setOrderOverride, applyOrder } from './store.js';

let inflight = null; // Promise of the running save
let queued = null; // latest order not sent yet
let onFailure = null;

/** The ids of the program list as currently shown (override included). */
export const currentOrder = () => programList().map((program) => program.id);

/**
 * Move one program from its place to index `to` of the current order. Returns the new order,
 * or null when nothing moves (unknown id, same place).
 */
export function movedOrder(id, to) {
  const order = currentOrder();
  const from = order.indexOf(Number(id));
  if (from === -1) return null;
  const target = Math.max(0, Math.min(order.length - 1, to));
  if (target === from) return null;
  order.splice(from, 1);
  order.splice(target, 0, Number(id));
  return order;
}

/**
 * Where a drop at height `y` goes, from the rows' boxes in list order ([{top, height}], e.g.
 * getBoundingClientRect()). Decided by the pointer's height only, not by the element under it,
 * so the gaps between rows and the padding above the first row land between the right rows:
 * before the first row whose middle is below `y`, else after the last. Returns
 * {index, after} (index into `boxes`), or null for an empty list.
 */
export function dropTarget(boxes, y) {
  if (!boxes || !boxes.length) return null;
  for (let i = 0; i < boxes.length; i += 1) {
    if (y < boxes[i].top + boxes[i].height / 2) return { index: i, after: false };
  }
  return { index: boxes.length - 1, after: true };
}

/**
 * Show `order` now and save it. onError(err) runs once if the save fails (after the rollback).
 * Resolves when every queued save has finished.
 */
export function saveOrder(order, { onError = null } = {}) {
  setOrderOverride(order);
  queued = order.slice();
  if (onError) onFailure = onError;
  if (!inflight) inflight = pump().finally(() => { inflight = null; });
  return inflight;
}

export const saving = () => inflight !== null;

async function pump() {
  while (queued) {
    const order = queued;
    queued = null;
    try {
      const data = await api.put('/api/programs/order', { order });
      if (queued) continue; // a newer order is waiting; it decides what is shown
      const programs = data && Array.isArray(data.programs) ? data.programs : null;
      applyOrder(programs ? programs.map((program) => program.id) : order);
      setOrderOverride(null);
    } catch (err) {
      queued = null;
      setOrderOverride(null); // back to the server's order
      const report = onFailure;
      onFailure = null;
      if (report) {
        try {
          report(err);
        } catch (cbErr) {
          console.error('reorder error handler failed', cbErr);
        }
      }
      return;
    }
  }
  onFailure = null;
}
