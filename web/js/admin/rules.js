// Settings > Rules (SPEC section 13).

import { replace } from '../dom.js';
import { page } from './common.js';

export function mountRules(container) {
  replace(container, page('Rules', ''));
  return { destroy() { replace(container); } };
}
