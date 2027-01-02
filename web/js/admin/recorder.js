// Settings > Flight recorder (SPEC section 13).

import { replace } from '../dom.js';
import { page } from './common.js';

export function mountRecorder(container) {
  replace(container, page('Flight recorder', ''));
  return { destroy() { replace(container); } };
}

/** The same for one program: its tab in the program view. */
export function mountProgramTimeline(container, programId) {
  replace(container, page('Flight recorder', ''));
  return { destroy() { replace(container); }, programId };
}
