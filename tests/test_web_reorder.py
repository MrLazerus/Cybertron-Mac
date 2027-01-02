"""Reordering the program list in the web UI: store order + reorder.js save/rollback (real ES
modules under Node >= 22, skipped otherwise), and static checks of the sidebar and Grid View.

Nothing here can run the drag gestures themselves (no DOM in Node); those were checked by hand
in a browser against the fake grid.
"""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

from node_support import NODE_FILTER
from test_web_messages import _node

WEB = Path(__file__).resolve().parent.parent / "web"

HARNESS = r"""
import { pathToFileURL } from 'node:url';
const web = process.argv[2];
const mod = (name) => import(pathToFileURL(`${web}/js/${name}`).href);

const waiting = [];           // fetches not yet answered: {url, init, resolve}
globalThis.window = globalThis;
globalThis.fetch = (url, init) => new Promise((resolve) => waiting.push({ url: String(url), init, resolve }));
function answer(status, body) {
  const next = waiting.shift();
  if (!next) throw new Error('no request is waiting');
  next.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));
  return next;
}
const tick = async () => { for (let i = 0; i < 5; i += 1) await new Promise((r) => setTimeout(r, 0)); };

const store = await mod('store.js');
const { saveOrder, movedOrder, currentOrder, saving, dropTarget } = await mod('reorder.js');
const results = {};
function check(name, cond, detail = '') { results[name] = cond ? true : `FAILED ${detail}`; }
const ids = () => store.programList().map((b) => b.id).join();
const program = (id, position, extra = {}) => ({ id, name: `B${id}`, position, status: 'idle', ...extra });
let programs = 0;
store.on('programs', () => { programs += 1; });

// --- order comes from position, the id breaks ties, a server without positions = id order --
store.applySnapshot({ programs: [program(1, 3), program(2, 1), program(3, 2)] });
check('snapshot_uses_position', ids() === '2,3,1', ids());
store.applySnapshot({ programs: [{ id: 5, name: 'x' }, { id: 4, name: 'y' }] });
check('no_position_is_id_order', ids() === '4,5', ids());
store.applySnapshot({ programs: [program(1, 1), program(2, 2), program(3, 3)] });

// --- movedOrder -------------------------------------------------------------------------------
check('moved_down', (movedOrder(1, 2) || []).join() === '2,3,1');
check('moved_up', (movedOrder(3, 0) || []).join() === '3,1,2');
check('moved_clamped', (movedOrder(1, 99) || []).join() === '2,3,1');
check('moved_same_place_is_null', movedOrder(2, 1) === null && movedOrder(9, 0) === null);

// --- optimistic save, success ----------------------------------------------------------------
{
  let failed = null;
  const done = saveOrder([3, 1, 2], { onError: (e) => { failed = e; } });
  check('optimistic_order_shown', ids() === '3,1,2', ids());
  await tick();
  const req = waiting[0];
  check('put_to_order_route', req && req.url === '/api/programs/order' && req.init.method === 'PUT');
  check('csrf_header_sent', req && req.init.headers['X-Cybertron'] === '1');
  check('body_is_order', req && JSON.parse(req.init.body).order.join() === '3,1,2');
  // A live update (old position) while the save runs must not move the row back.
  store.applyEvent('program.updated', { program: program(3, 3, { status: 'working' }) });
  check('live_update_does_not_fight', ids() === '3,1,2', ids());
  store.applySnapshot({ programs: [program(1, 1), program(2, 2), program(3, 3)] });
  check('resync_does_not_fight', ids() === '3,1,2', ids());
  answer(200, { programs: [program(3, 1), program(1, 2), program(2, 3)] });
  await done;
  check('confirmed_order_kept', ids() === '3,1,2' && !store.hasOrderOverride() && !saving(), ids());
  check('positions_stored', store.getProgram(3).position === 1 && store.getProgram(2).position === 3);
  check('no_error_on_success', failed === null);
}

// --- failure rolls back to the last confirmed order -------------------------------------------
{
  let failed = null;
  const done = saveOrder([1, 2, 3], { onError: (e) => { failed = e; } });
  check('second_optimistic', ids() === '1,2,3', ids());
  await tick();
  answer(409, { error: 'The list of programs has changed meanwhile; reload and try again' });
  await done;
  check('rolled_back', ids() === '3,1,2' && !store.hasOrderOverride(), ids());
  check('error_reported', failed && failed.status === 409 && /changed/.test(failed.message), String(failed));
}

// --- quick moves: one request at a time, only the latest order is sent next --------------------
{
  const done = saveOrder([1, 3, 2]);
  await tick();
  saveOrder([2, 1, 3]);
  saveOrder([2, 3, 1]);
  check('one_request_in_flight', waiting.length === 1, String(waiting.length));
  check('latest_shown', ids() === '2,3,1', ids());
  answer(200, { programs: [program(1, 1), program(3, 2), program(2, 3)] });
  await tick();
  check('first_reply_does_not_win', ids() === '2,3,1', ids());
  check('coalesced_second_request', waiting.length === 1 && JSON.parse(waiting[0].init.body).order.join() === '2,3,1');
  answer(200, { programs: [program(2, 1), program(3, 2), program(1, 3)] });
  await done;
  check('coalesced_confirmed', ids() === '2,3,1' && !saving() && !store.hasOrderOverride(), ids());
}

// --- another tab reorders: programs.reordered and program.updated with a new position ---------------
{
  const before = programs;
  store.applyEvent('programs.reordered', { order: [1, 2, 3] });
  check('event_applies_order', ids() === '1,2,3' && programs > before, ids());
  store.applyEvent('program.updated', { program: program(1, 9) });
  check('position_in_update_moves', ids() === '2,3,1', ids());
  const n = programs;
  store.applyEvent('program.updated', { program: program(1, 9, { status: 'working' }) });
  check('same_position_no_list_event', programs === n);
}

// --- a program created during a save is shown last, not lost ---------------------------------
{
  const done = saveOrder([3, 2, 1]);
  store.applyEvent('program.updated', { program: program(7, 10) });
  check('new_program_last_during_save', ids() === '3,2,1,7', ids());
  check('current_order_has_new', currentOrder().join() === '3,2,1,7');
  await tick();
  answer(200, { programs: [program(3, 1), program(2, 2), program(1, 3), program(7, 10)] });
  await done;
  check('new_program_after_confirm', ids() === '3,2,1,7', ids());
}

// --- drop position from the pointer's height: gaps and padding are not "the end" -----------
{
  // five 40px rows with 2px gaps, starting below 8px of padding
  const boxes = [0, 1, 2, 3, 4].map((i) => ({ top: 8 + i * 42, height: 40 }));
  const at = (y) => JSON.stringify(dropTarget(boxes, y));
  check('drop_top_padding_is_first', at(2) === '{"index":0,"after":false}', at(2));
  check('drop_upper_half', at(10) === '{"index":0,"after":false}', at(10));
  check('drop_lower_half_is_before_next', at(40) === '{"index":1,"after":false}', at(40));
  check('drop_gap_is_between', at(49) === '{"index":1,"after":false}', at(49));
  check('drop_gap_lower_rows', at(133) === '{"index":3,"after":false}', at(133));
  check('drop_below_last', at(500) === '{"index":4,"after":true}', at(500));
  check('drop_empty_list', dropTarget([], 10) === null);
}

console.log(JSON.stringify(results));
process.exit(0);
"""


def js(name: str) -> str:
    return (WEB / "js" / name).read_text(encoding="utf-8")


class ReorderStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = _node()
        if not node:
            raise unittest.SkipTest("needs Node >= 22 on the dev machine")
        proc = subprocess.run([node, *NODE_FILTER, "--input-type=module", "-", str(WEB)], input=HARNESS,
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(f"harness crashed:\n{proc.stdout}\n{proc.stderr}")
        cls.results = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_every_check_passed(self):
        self.assertGreaterEqual(len(self.results), 29)
        failed = {k: v for k, v in self.results.items() if v is not True}
        self.assertEqual(failed, {})


class SidebarStaticTests(unittest.TestCase):
    def setUp(self):
        self.src = js("views/sidebar.js")

    def test_keyboard_move_and_announcement(self):
        self.assertIn("e.altKey", self.src)
        self.assertIn("'aria-keyshortcuts': 'Alt+ArrowUp Alt+ArrowDown'", self.src)
        self.assertIn("'aria-live': 'polite'", self.src)
        self.assertIn("moved to position", self.src)

    def test_filter_disables_dragging_and_says_why(self):
        self.assertIn("setAttr(row.link, 'draggable', filtered ? 'false' : 'true')", self.src)
        self.assertIn("setAttr(row.link, 'title', filtered ? FILTER_HINT : null)", self.src)

    def test_no_rerender_during_a_drag_and_focus_is_kept(self):
        render = self.src[self.src.index("function render() {"):]
        self.assertIn("if (drag) return;", render[:200])
        self.assertIn("focused.focus()", render)
        self.assertIn("list.addEventListener('dragend', endDrag)", self.src)

    def test_drags_from_elsewhere_are_ignored(self):
        over = self.src[self.src.index("addEventListener('dragover'"):]
        self.assertIn("if (!drag) return;", over[:120])

    def test_drop_position_comes_from_the_pointer_height(self):
        spot = self.src[self.src.index("function dropSpot(e)"):]
        spot = spot[:spot.index("\n  }\n")]
        self.assertIn("dropTarget(", spot)
        self.assertIn("e.clientY", spot)
        self.assertNotIn("e.target", spot)

    def test_rollback_reports_the_error(self):
        self.assertIn("toastError(err", self.src)

    def test_no_inline_styles(self):
        for name in ("views/sidebar.js", "reorder.js", "views/grid.js"):
            self.assertIsNone(re.search(r"\.style\.|style:", js(name)), name)


class GridOrderTests(unittest.TestCase):
    def test_tiles_follow_the_list_order(self):
        src = js("views/grid.js")
        self.assertIn("wrap.children[index] !== node", src)
        self.assertIn("programList()", src)


if __name__ == "__main__":
    unittest.main()
