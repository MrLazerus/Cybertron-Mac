// Settings > Phones (SPEC section 13).

import { replace } from '../dom.js';
import { page } from './common.js';

export function mountPhones(container) {
  replace(container, page('Phones', ''));
  return { destroy() { replace(container); } };
}
