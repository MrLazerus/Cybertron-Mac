// Settings > Snapshots (SPEC section 13).

import { replace } from '../dom.js';
import { page } from './common.js';

export function mountSnapshots(container) {
  replace(container, page('Snapshots', ''));
  return { destroy() { replace(container); } };
}

/** The same for one program: its tab in the program view. */
export function mountProgramSnapshots(container, programId) {
  replace(container, page('Snapshots', ''));
  return { destroy() { replace(container); }, programId };
}
