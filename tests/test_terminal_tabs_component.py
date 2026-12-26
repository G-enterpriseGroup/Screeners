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
const args = {tabs:["HOLDINGS", "GEX", "RISK SIZING"], active:"HOLDINGS", storage_key:"fixture"};
function render(extra={}) { listeners.get("message")({data:{type:"streamlit:render", args:{...args,...extra}}}); }
function values() { return messages.filter(message => message.type === "streamlit:setComponentValue").map(message => message.value); }
function tab(label) { return root.children.find(element => element.textContent === label); }
render();
'''


@unittest.skipUnless(NODE, "Node is required for tab pointer protocol tests")
class TerminalTabsComponentTests(unittest.TestCase):
    def run_node(self, scenario):
        source = re.search(r"<script>(.*?)</script>", COMPONENT.read_text(), re.S).group(1)
        program = "const SOURCE = " + json.dumps(source) + ";\n" + HARNESS + scenario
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
