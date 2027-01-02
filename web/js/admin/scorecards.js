// Settings > Model scorecards (SPEC section 13).

import { replace } from '../dom.js';
import { page } from './common.js';

export function mountScorecards(container) {
  replace(container, page('Model scorecards', ''));
  return { destroy() { replace(container); } };
}
