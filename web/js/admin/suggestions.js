// Settings > Role suggestions (SPEC section 13).

import { replace } from '../dom.js';
import { page } from './common.js';

export function mountSuggestions(container) {
  replace(container, page('Role suggestions', ''));
  return { destroy() { replace(container); } };
}
