"""Run the production tab component's pointer/scroll protocol without a broker."""

import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest


COMPONENT = Path(__file__).resolve().parents[1] / "src/components/terminal_tabs_v3/index.html"
NODE = shutil.which("node")

HARNESS = r'''
const vm = require("vm");
const assert = require("assert").strict;
const messages = [], listeners = new Map(), stored = new Map();
class Element {
  constructor() {
    this.children = []; this.listeners = new Map(); this.className = ""; this.attributes = {};
    this.scrollLeft = 0; this.parent = null;
    this.classList = {
      add:(...names) => { this.className += " " + names.join(" "); },
      remove:(...names) => { this.className = this.className.split(/\s+/).filter(name => !names.includes(name)).join(" "); }
    };
  }
  set innerHTML(value) { this.children = []; }
  appendChild(child) { this.children.push(child); child.parent = this; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(type, callback) { this.listeners.set(type, callback); }
  setPointerCapture() {}
  releasePointerCapture() {}
  getBoundingClientRect() {
    const left = this.parent.children.indexOf(this) * 100 - this.parent.scrollLeft;
    return {left, right:left + 100, top:0, bottom:40, width:100, height:40};
  }
  emit(type, extra={}) {
    const event = {pointerId:1, pointerType:"mouse", button:0, clientX:150, clientY:20,
      preventDefault() { this.prevented = true; }, stopPropagation() {}, ...extra};
    this.listeners.get(type)(event); return event;
  }
}
const root = new Element(), body = new Element();
const document = {body, getElementById:() => root, createElement:() => new Element(),
  querySelectorAll:() => root.children.filter(element => element.className.split(/\s+/).includes("tab"))};
const window = {parent:{postMessage:value => messages.push(value)},
  requestAnimationFrame:callback => callback(), addEventListener:(type, callback) => listeners.set(type, callback)};
const localStorage = {setItem:(key,value) => stored.set(key,value), getItem:key => stored.get(key)};
vm.runInNewContext(SOURCE, {window, document, localStorage, console});
const args = {tabs:["HOLDINGS", "GEX", "RISK SIZING"], active:"HOLDINGS", storage_key:"fixture", ...INITIAL_ARGS};
function render(extra={}) { listeners.get("message")({data:{type:"streamlit:render", args:{...args,...extra}}}); }
function values() { return messages.filter(message => message.type === "streamlit:setComponentValue").map(message => message.value); }
function tab(label) { return root.children.find(element => element.textContent === label); }
if (INITIAL_SAVED) stored.set(args.storage_key, JSON.stringify(INITIAL_SAVED));
render();
'''


@unittest.skipUnless(NODE, "Node is required for tab pointer protocol tests")
class TerminalTabsComponentTests(unittest.TestCase):
    def run_node(self, scenario, *, initial_args=None, saved_state=None):
        source = re.search(r"<script>(.*?)</script>", COMPONENT.read_text(), re.S).group(1)
        program = ("const SOURCE = " + json.dumps(source) + ";\n"
                   + "const INITIAL_ARGS = " + json.dumps(initial_args or {}) + ";\n"
                   + "const INITIAL_SAVED = " + json.dumps(saved_state) + ";\n"
                   + HARNESS + scenario)
        result = subprocess.run([NODE], input=program, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_mouse_release_in_scrollbar_gutter_does_not_select_a_tab(self):
        self.run_node(r'''
const gex = tab("GEX");
gex.emit("pointerdown"); gex.emit("pointerup", {clientY:45});
assert.equal(values().length, 0);
assert.equal(tab("HOLDINGS").attributes["aria-selected"], "true");
const clicked = tab("GEX"); clicked.emit("pointerdown"); clicked.emit("pointerup");
assert.equal(values().length, 1); assert.equal(values()[0].active, "GEX");
assert.equal(values()[0].action, "select");
''')

    def test_touch_swipe_scrolls_without_reordering_and_tap_still_selects(self):
        self.run_node(r'''
const gex = tab("GEX");
gex.emit("pointerdown", {pointerType:"touch"});
const move = gex.emit("pointermove", {pointerType:"touch", clientX:270});
assert(!move.prevented); gex.emit("pointercancel", {pointerType:"touch"});
assert.equal(values().length, 0);
const tapped = tab("GEX");
tapped.emit("pointerdown", {pointerType:"touch"}); tapped.emit("pointerup", {pointerType:"touch"});
assert.equal(values().length, 1); assert.equal(values()[0].active, "GEX");
assert.equal(values()[0].action, "select");
assert.deepEqual(Array.from(values()[0].order), args.tabs);
''')

    def test_native_touch_scroll_preserves_touched_nodes_and_swipe_cannot_select(self):
        self.run_node(r'''
const gex = tab("GEX");
gex.emit("pointerdown", {pointerType:"touch"});
gex.emit("pointercancel", {pointerType:"touch"});
assert.equal(tab("GEX"), gex);
gex.emit("pointerdown", {pointerType:"touch"});
gex.emit("pointerup", {pointerType:"touch", clientX:175});
assert.equal(tab("GEX"), gex);
assert.equal(values().length, 0);
''')

    def test_scroll_cancellation_applies_props_queued_during_touch(self):
        self.run_node(r'''
const gex = tab("GEX"); gex.emit("pointerdown", {pointerType:"touch"});
render({active:"RISK SIZING"});
assert.equal(tab("HOLDINGS").attributes["aria-selected"], "true");
gex.emit("pointercancel", {pointerType:"touch"});
assert.equal(tab("RISK SIZING").attributes["aria-selected"], "true");
assert.equal(values().length, 0);
''')

    def test_mouse_drag_keyboard_selection_and_scroll_position_remain_supported(self):
        self.run_node(r'''
root.scrollLeft = 25;
const gex = tab("GEX");
gex.emit("pointerdown"); gex.emit("pointermove", {clientX:300}); gex.emit("pointerup", {clientX:300});
assert.equal(values()[0].action, "reorder"); assert.equal(values()[0].active, "HOLDINGS");
assert.deepEqual(Array.from(values()[0].order), ["HOLDINGS", "RISK SIZING", "GEX"]);
assert.equal(root.scrollLeft, 25);
render({tabs:values()[0].order});
tab("RISK SIZING").emit("keydown", {key:"Enter"});
assert.equal(values()[1].active, "RISK SIZING"); assert.equal(values()[1].action, "select");
assert(messages.filter(message => message.type === "streamlit:setFrameHeight").every(message => message.height === 48));
''')

    def test_bridge_is_first_and_other_tabs_keep_their_relative_order(self):
        self.run_node(r'''
render({tabs:["GEX", "HOLDINGS", "BRIDGE", "RISK SIZING"], active:"HOLDINGS"});
assert.deepEqual(root.children.filter(element => element.attributes.role === "tab").map(element => element.textContent),
  ["BRIDGE", "GEX", "HOLDINGS", "RISK SIZING"]);
const bridge = tab("BRIDGE");
bridge.emit("pointerdown", {clientX:50}); bridge.emit("pointermove", {clientX:350}); bridge.emit("pointerup", {clientX:350});
assert.equal(values().length, 0);
assert.equal(root.children[0].textContent, "BRIDGE");
''')

    def test_scanner_revision_overrides_pending_selection_and_old_props(self):
        self.run_node(r'''
tab("GEX").emit("keydown", {key:"Enter"});
assert.equal(values()[0].route_revision, 0);
render({tabs:["BRIDGE", ...args.tabs], active:"BRIDGE", route_revision:1});
assert.equal(tab("BRIDGE").attributes["aria-selected"], "true");
assert.equal(JSON.parse(stored.get("fixture")).active, "BRIDGE");
render({active:"GEX", route_revision:0});
assert.equal(tab("BRIDGE").attributes["aria-selected"], "true");
tab("HOLDINGS").emit("keydown", {key:"Enter"});
assert.equal(values()[1].active, "HOLDINGS");
assert.equal(values()[1].route_revision, 1);
''')

    def test_scanner_request_queued_during_touch_applies_after_cancellation(self):
        self.run_node(r'''
const gex = tab("GEX"); gex.emit("pointerdown", {pointerType:"touch"});
render({tabs:["BRIDGE", ...args.tabs], active:"BRIDGE", route_revision:2});
assert.equal(tab("HOLDINGS").attributes["aria-selected"], "true");
gex.emit("pointercancel", {pointerType:"touch"});
assert.equal(tab("BRIDGE").attributes["aria-selected"], "true");
assert.equal(values().length, 0);
''')

    def test_browser_saved_layout_migrates_bridge_first_and_retains_active(self):
        self.run_node(r'''
assert.equal(root.children[0].textContent, "BRIDGE");
assert.equal(tab("GEX").attributes["aria-selected"], "true");
assert.equal(values()[0].action, "restore");
assert.deepEqual(Array.from(values()[0].order), ["BRIDGE", "GEX", "HOLDINGS"]);
''', initial_args={"tabs": ["BRIDGE", "HOLDINGS", "GEX"], "active": "BRIDGE"},
             saved_state={"order": ["GEX", "HOLDINGS"], "active": "GEX"})

    def test_handoff_on_component_mount_overrides_saved_active_tab(self):
        self.run_node(r'''
assert.equal(root.children[0].textContent, "BRIDGE");
assert.equal(tab("BRIDGE").attributes["aria-selected"], "true");
assert.equal(JSON.parse(stored.get("fixture")).active, "BRIDGE");
assert.equal(values().length, 0);
''', initial_args={"tabs": ["BRIDGE", "HOLDINGS", "GEX"], "active": "BRIDGE", "route_revision": 1},
             saved_state={"order": ["GEX", "HOLDINGS"], "active": "GEX"})
