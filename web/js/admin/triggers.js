// Settings > Triggers (SPEC section 13).

import { replace } from '../dom.js';
import { page } from './common.js';

export function mountTriggers(container) {
  replace(container, page('Triggers', ''));
  return { destroy() { replace(container); } };
}
