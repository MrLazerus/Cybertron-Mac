// Settings > Machines (SPEC section 13).

import { replace } from '../dom.js';
import { page } from './common.js';

export function mountMachines(container) {
  replace(container, page('Machines', ''));
  return { destroy() { replace(container); } };
}
