"""Regression unit tests for surgical TCK compatibility fixes in invisible_core.

Covers:
1. Linear-time bytearray pipe reader in `juggler/connection.py` (large multi-chunk payloads).
2. `InjectedScript.content(include_shadow=False|True)` doctype, root `<html>` shell, and shadow DOM serialization.
3. `ContextDestroyed` / `FrameDetached` (`is disposed.`) classification, `_READS["innerText"]` HTMLElement guard,
   O(1)-IPC `query_selector_all`, and pipelined batch adoption (`nodes_to_caller`, `adopt_array_to_caller`,
   `eval_on_selector_all_in_caller`, `release_many`, `dispose_many`).
4. `Actions`: `wait_for_selector` `ContextDestroyed` retry + timeout prefix, hit-target `intercepts pointer events`
   + action timeout prefix, `scroll="none"`, `non-inert` (`element is inert`) on `fill()`, and `force=True`
   visibility check on empty / zero-area quads (`<br>`, `display:none`).
5. Synced Playwright 1.66.1 `injected.js` compatibility (`non-inert`, 2-arg `elementState`, `expect` missing element,
   `asLocator` for `internal:control=any-frame`, `fill`/`selectOptions` stealth hooks).
6. `network.cookie.valueless_cookie = False` in `prefs.py`.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import threading
import time
from typing import Any, List, Optional

import pytest

from invisible_core._fpforge import generate_profile
from invisible_core.juggler._behaviour import PageActs
from invisible_core.juggler.actions import Actions, ElementNotActionable
from invisible_core.juggler.connection import (
    NUL, Connection, EventListeners, PendingReply, ProtocolError, ReplyTimeout,
)
from invisible_core.juggler.injected import (
    CALLER_WORLD, UTILITY_WORLD, _READS, ContextDestroyed, EvaluationError,
    FrameDetached, InjectedScript,
)
from invisible_core.prefs import compose_session_prefs, translate_profile_to_prefs

pytestmark = pytest.mark.unit

NODE = shutil.which("node")


# ── 1. Linear-time pipe reader ──────────────────────────────────────────────

def test_pipe_reader_parses_large_multi_chunk_payload_in_linear_time():
    """A large (>16 MB) NUL-delimited reply split across hundreds of pipe reads
    plus consecutive NUL separators and trailing events parses cleanly and fast."""
    r_to_browser, w_to_browser = os.pipe()
    r_from_browser, w_from_browser = os.pipe()
    conn = Connection(w_to_browser, r_from_browser)
    events: List[tuple] = []
    conn.add_listener(lambda m, p, s: events.append((m, p, s)))

    payload_str = "x" * (16 * 1024 * 1024)
    big_reply = json.dumps({"id": 1, "result": {"value": payload_str}}).encode("utf-8")
    ev1 = json.dumps({"method": "Page.frameNavigated", "params": {"ok": 1}, "sessionId": "S1"}).encode("utf-8")
    ev2 = json.dumps({"method": "Page.loadEventFired", "params": {"ok": 2}, "sessionId": "S1"}).encode("utf-8")
    wire = NUL + big_reply + NUL + NUL + ev1 + NUL + ev2 + NUL

    def browser_side():
        try:
            # Consume the outgoing request from the client.
            os.read(r_to_browser, 4096)
            step = 65536
            mv = memoryview(wire)
            for off in range(0, len(wire), step):
                chunk = mv[off:off + step]
                written = 0
                while written < len(chunk):
                    written += os.write(w_from_browser, chunk[written:])
        finally:
            os.close(r_to_browser)
            os.close(w_from_browser)

    t = threading.Thread(target=browser_side, daemon=True)
    t.start()
    try:
        started = time.monotonic()
        res = conn.send("Runtime.evaluate", {"expression": "big"}, timeout=15.0)
        elapsed = time.monotonic() - started
        assert res["value"] == payload_str
        assert elapsed < 5.0, f"16 MB pipe read took too long: {elapsed:.2f}s"
        # Wait briefly for the two trailing events in the same stream.
        deadline = time.monotonic() + 2.0
        while len(events) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert events == [
            ("Page.frameNavigated", {"ok": 1}, "S1"),
            ("Page.loadEventFired", {"ok": 2}, "S1"),
        ]
    finally:
        conn.close()
        t.join(timeout=5.0)


def test_reply_timeout_message_remains_unchanged():
    """Keep PendingReply.wait's ReplyTimeout wording intact for existing gates."""
    r_to, w_to = os.pipe()
    r_from, w_from = os.pipe()
    conn = Connection(w_to, r_from)
    try:
        with pytest.raises(ReplyTimeout, match=r"Page\.noop: no response in 0s"):
            conn.send("Page.noop", {}, timeout=0.05)
    finally:
        conn.close()
        os.close(r_to)
        os.close(w_from)


# ── 2. InjectedScript.content() ─────────────────────────────────────────────

def _capture_content_expr(*, include_shadow: bool = False) -> str:
    captured: List[str] = []

    class _FakeInj(InjectedScript):
        def __init__(self):
            pass

        def evaluate(self, frame_id: str, expression: str, **kw: Any) -> Any:
            captured.append(expression)
            return ""

    inj = _FakeInj()
    if include_shadow:
        inj.content("f1", include_shadow=True)
    else:
        inj.content("f1")
    return captured[0]


def test_content_default_and_shadow_expressions_executed_in_node():
    """Execute the real JS emitted by `InjectedScript.content()` in Node against
    doctypes, `<html ...>` shells, missing documentElement, and nested shadows."""
    assert NODE, "node is required"
    expr_default = _capture_content_expr(include_shadow=False)
    expr_shadow = _capture_content_expr(include_shadow=True)

    driver = r"""
const [exprDefault, exprShadow] = JSON.parse(process.argv[1]);
function run(expr, doc) {
  return new Function("document", "return " + expr)(doc);
}
function mkDoc({ doctype = null, outerHTML = "<html><head></head><body><div>hello</div></body></html>",
                 shell = "<html></html>", innerHTML = "<head></head><body><div>hello</div></body>",
                 nodes = [], noRoot = false }) {
  const docEl = noRoot ? null : {
    outerHTML,
    cloneNode(deep) {
      if (deep !== false) throw new Error("expected shallow cloneNode(false)");
      return { outerHTML: shell };
    },
    getHTML(opts) {
      if (!opts || opts.serializableShadowRoots !== true || !Array.isArray(opts.shadowRoots))
        throw new Error("unexpected getHTML opts: " + JSON.stringify(opts));
      return innerHTML + "<!--roots:" + opts.shadowRoots.map(r => r.id).join(",") + "-->";
    },
  };
  return {
    doctype,
    documentElement: docEl,
    querySelectorAll(sel) {
      if (sel !== "*") throw new Error("unexpected selector: " + sel);
      return nodes;
    },
  };
}

const out = {};
// 1. Default without doctype preserves <html ...></html>
out.noDoctype = run(exprDefault, mkDoc({
  outerHTML: '<html lang="en"><head></head><body><div>hello</div></body></html>',
}));
// 2. HTML5 doctype
out.html5 = run(exprDefault, mkDoc({
  doctype: { name: "html", publicId: "", systemId: "" },
}));
// 3. PUBLIC + SYSTEM doctype (no SYSTEM keyword between them)
out.pubSys = run(exprDefault, mkDoc({
  doctype: { name: "html", publicId: "-//W3C//DTD HTML 4.01//EN", systemId: "http://www.w3.org/TR/html4/strict.dtd" },
}));
// 4. PUBLIC only
out.pubOnly = run(exprDefault, mkDoc({
  doctype: { name: "html", publicId: "-//W3C//DTD HTML 4.01 Transitional//EN", systemId: "" },
}));
// 5. SYSTEM only
out.sysOnly = run(exprDefault, mkDoc({
  doctype: { name: "html", publicId: "", systemId: "http://example.com/dtd" },
}));
// 6. Missing documentElement
out.noRoot = run(exprDefault, mkDoc({
  doctype: { name: "html", publicId: "", systemId: "" },
  noRoot: true,
}));
// 7. include_shadow=True collects nested shadow roots and wraps inside <html attr>...</html>
const nestedRoot = { id: "nested", querySelectorAll: () => [] };
const closedRoot = { id: "closed", querySelectorAll: () => [{ shadowRoot: nestedRoot }] };
out.shadow = run(exprShadow, mkDoc({
  doctype: { name: "html", publicId: "", systemId: "" },
  shell: '<html data-x="1"></html>',
  innerHTML: "<head></head><body><x-host></x-host></body>",
  nodes: [{ shadowRoot: closedRoot }, { shadowRoot: null }],
}));
// 8. include_shadow=True with self-closing XML root (no '</') does not slice with -1
out.selfClosing = run(exprShadow, mkDoc({
  shell: "<svg/>",
  innerHTML: "",
  nodes: [],
}));
process.stdout.write(JSON.stringify(out));
"""
    done = subprocess.run(
        [NODE, "-e", driver, json.dumps([expr_default, expr_shadow])],
        capture_output=True, text=True, check=True, timeout=30,
    )
    res = json.loads(done.stdout)
    assert res["noDoctype"] == '<html lang="en"><head></head><body><div>hello</div></body></html>'
    assert res["html5"] == "<!DOCTYPE html><html><head></head><body><div>hello</div></body></html>"
    assert res["pubSys"] == (
        '<!DOCTYPE html PUBLIC "-//W3C//DTD HTML 4.01//EN" '
        '"http://www.w3.org/TR/html4/strict.dtd">'
        "<html><head></head><body><div>hello</div></body></html>"
    )
    assert res["pubOnly"] == (
        '<!DOCTYPE html PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN">'
        "<html><head></head><body><div>hello</div></body></html>"
    )
    assert res["sysOnly"] == (
        '<!DOCTYPE html SYSTEM "http://example.com/dtd">'
        "<html><head></head><body><div>hello</div></body></html>"
    )
    assert res["noRoot"] == "<!DOCTYPE html>"
    assert res["shadow"] == (
        '<!DOCTYPE html><html data-x="1"><head></head><body><x-host></x-host></body>'
        "<!--roots:closed,nested--></html>"
    )
    assert res["selfClosing"] == "<svg/>"


# ── 3. ContextDestroyed / FrameDetached / innerText / batch adoption ────────

class _ErrorEngine(EventListeners):
    def __init__(self, error_msg: str):
        super().__init__()
        self.error_msg = error_msg

    def world(self, frame_id: str, context_id: str, name: str = UTILITY_WORLD):
        self.dispatch_event(
            "Runtime.executionContextCreated",
            {"executionContextId": context_id, "auxData": {"frameId": frame_id, "name": name}},
            "S1",
        )

    def send(self, method: str, params=None, session=None, timeout=None):
        raise ProtocolError(f"{method}: {self.error_msg}")


@pytest.mark.parametrize("engine_msg", [
    "evaluation terminated",
    "Cannot find context with specified id",
    "Inspected target navigated or closed",
    "Failed to find execution context with id = id-9",
    "Execution context was destroyed!",
])
def test_send_in_classifies_all_context_gone_shapes_as_context_destroyed(engine_msg):
    engine = _ErrorEngine(engine_msg)
    inj = InjectedScript(engine, "S1")
    engine.world("f1", "c1")
    with pytest.raises(ContextDestroyed):
        inj.call_raw("c1", "() => 1", [])
    assert ("f1", UTILITY_WORLD) not in inj.contexts


@pytest.mark.parametrize("engine_msg", [
    'Failed "callFunction": content::1/2/3 is disposed.',
    'Failed "evaluate": connector for namespace "page" in channel "content::1/2/3" is disposed.',
])
def test_send_in_classifies_simple_channel_disposed_as_frame_detached(engine_msg):
    engine = _ErrorEngine(engine_msg)
    inj = InjectedScript(engine, "S1")
    engine.world("f1", "c1")
    with pytest.raises(FrameDetached, match="Frame was detached"):
        inj.call_raw("c1", "() => 1", [])
    assert ("f1", UTILITY_WORLD) not in inj.contexts


def test_inner_text_read_guards_non_html_elements_in_node():
    assert NODE, "node is required"
    js_fn = _READS["innerText"]
    driver = r"""
const fn = eval(process.argv[1]);
const results = {};
results.html = fn(null, { nodeType: 1, namespaceURI: "http://www.w3.org/1999/xhtml", innerText: "hello" });
for (const [label, node] of [
  ["svg", { nodeType: 1, namespaceURI: "http://www.w3.org/2000/svg", innerText: undefined }],
  ["xml", { nodeType: 1, namespaceURI: null }],
  ["text", { nodeType: 3 }],
  ["null", null],
]) {
  try {
    fn(null, node);
    results[label] = "NO_THROW";
  } catch (e) {
    results[label] = e.message;
  }
}
process.stdout.write(JSON.stringify(results));
"""
    done = subprocess.run([NODE, "-e", driver, js_fn], capture_output=True, text=True, check=True, timeout=30)
    res = json.loads(done.stdout)
    assert res["html"] == "hello"
    for bad in ("svg", "xml", "text", "null"):
        assert res[bad] == "Node is not an HTMLElement", (bad, res[bad])


class _BatchPipeConnection(Connection):
    """Subclass of Connection without real OS pipes, recording pipelined calls."""

    def __init__(self, count: int, *, fail_at: Optional[int] = None,
                 fail_msg: Optional[str] = None, null_at: Optional[int] = None):
        EventListeners.__init__(self)
        self.count = count
        self.fail_at = fail_at
        self.fail_msg = fail_msg
        self.null_at = null_at
        self.sent: List[tuple] = []
        self.async_sent: List[tuple] = []
        self.posted: List[tuple] = []
        self._array_chunks: List[int] = []
        self._adopt_counter = 0

    def send(self, method: str, params=None, session=None, timeout=None):
        params = params or {}
        self.sent.append((method, params))
        if method == "Runtime.evaluate" and not params.get("returnByValue"):
            return {"result": {"objectId": "injected-script"}}
        if method == "Runtime.callFunction":
            decl = params["functionDeclaration"]
            args = params.get("args") or []
            if "querySelectorAll" in decl:
                return {"result": {"objectId": "util-arr"}}
            if decl == "() => []":
                return {"result": {"objectId": "caller-empty-arr"}}
            if decl == "(...a) => a":
                self._array_chunks.append(len(args))
                return {"result": {"objectId": "caller-arr"}}
            if "arr.push(...a)" in decl:
                self._array_chunks.append(len(args) - 1)
                return {"result": {"value": None}}
            if "(elements, arg) =>" in decl:
                return {"result": {"value": sum(self._array_chunks)}}
            return {"result": {"value": None}}
        if method == "Runtime.getObjectProperties":
            # Emit indices out of lexicographic order ("10" before "2") to verify numeric sort.
            props = [
                {"name": str(i), "value": {"objectId": f"u-{i}"}}
                for i in reversed(range(self.count))
            ]
            props.append({"name": "length", "value": {"value": self.count}})
            return {"properties": props}
        if method == "Page.adoptNode":
            return self._do_adopt(params)
        return {}

    def _do_adopt(self, params: dict) -> dict:
        idx = self._adopt_counter
        self._adopt_counter += 1
        if self.fail_at is not None and idx == self.fail_at:
            raise ProtocolError(f"Page.adoptNode: {self.fail_msg}")
        if self.null_at is not None and idx == self.null_at:
            return {"remoteObject": None}
        return {"remoteObject": {"objectId": "c-" + params["objectId"]}}

    def send_async(self, method: str, params=None, session=None) -> PendingReply:
        params = params or {}
        self.async_sent.append((method, params))
        ready = threading.Event()
        box: list = []
        try:
            res = self._do_adopt(params)
            box.append(({"result": res}, 0))
        except ProtocolError as exc:
            box.append(({"error": {"message": str(exc)}}, 0))
        ready.set()
        return PendingReply(self, method, len(self.async_sent), ready, box)

    def post(self, method: str, params=None, session=None) -> None:
        self.posted.append((method, dict(params or {})))


def _make_batch_injected(conn: _BatchPipeConnection) -> InjectedScript:
    inj = InjectedScript(conn, "S1")
    conn.dispatch_event(
        "Runtime.executionContextCreated",
        {"executionContextId": "util-1", "auxData": {"frameId": "f1", "name": UTILITY_WORLD}},
        "S1",
    )
    conn.dispatch_event(
        "Runtime.executionContextCreated",
        {"executionContextId": "caller-1", "auxData": {"frameId": "f1", "name": CALLER_WORLD}},
        "S1",
    )
    return inj


def test_query_selector_all_reads_array_in_two_ipcs_in_numeric_order():
    conn = _BatchPipeConnection(count=15)
    inj = _make_batch_injected(conn)
    ids = inj.query_selector_all("f1", "div")
    assert ids == [f"u-{i}" for i in range(15)]
    methods = [m for m, _ in conn.sent]
    assert methods.count("Runtime.callFunction") == 1
    assert methods.count("Runtime.getObjectProperties") == 1
    assert ("Runtime.disposeObject", {"executionContextId": "util-1", "objectId": "util-arr"}) in conn.posted


def test_eval_on_selector_all_in_caller_handles_8192_nodes_batched_and_cleans_up():
    conn = _BatchPipeConnection(count=8192)
    inj = _make_batch_injected(conn)
    started = time.monotonic()
    total = inj.eval_on_selector_all_in_caller("f1", "div", "els => els.length")
    elapsed = time.monotonic() - started
    assert total == 8192
    assert elapsed < 2.0, f"batched 8192-node eval took {elapsed:.2f}s"
    # Pipelined via send_async, never blocking one-by-one via send
    assert len(conn.async_sent) == 8192
    assert not any(m == "Page.adoptNode" for m, _ in conn.sent)
    # Caller array built in chunks of <= 4096 arguments
    assert conn._array_chunks == [4096, 4096]
    # All 8192 caller-world individual copies + caller-arr + 8192 utility nodes + util-arr disposed
    disposed_caller = {p["objectId"] for m, p in conn.posted
                       if m == "Runtime.disposeObject" and p["executionContextId"] == "caller-1"}
    disposed_util = {p["objectId"] for m, p in conn.posted
                     if m == "Runtime.disposeObject" and p["executionContextId"] == "util-1"}
    assert "caller-arr" in disposed_caller
    assert len(disposed_caller) == 8193
    assert "util-arr" in disposed_util
    assert len(disposed_util) == 8193


def test_adopt_array_to_caller_empty_and_detached_and_mid_batch_error():
    # Empty list -> empty array in 1 call, zero adoptNode
    c_empty = _BatchPipeConnection(count=0)
    inj_empty = _make_batch_injected(c_empty)
    assert inj_empty.adopt_array_to_caller("f1", []) == "caller-empty-arr"
    assert not c_empty.async_sent

    # Detached node -> releases already-adopted copies and returns None
    c_null = _BatchPipeConnection(count=5, null_at=3)
    inj_null = _make_batch_injected(c_null)
    assert inj_null.adopt_array_to_caller("f1", [f"u-{i}" for i in range(5)]) is None
    disposed_caller = {p["objectId"] for m, p in c_null.posted if p["executionContextId"] == "caller-1"}
    assert disposed_caller == {"c-u-0", "c-u-1", "c-u-2", "c-u-4"}

    # Mid-batch "is disposed." -> raises FrameDetached and releases already-adopted copies
    c_err = _BatchPipeConnection(count=5, fail_at=2, fail_msg='Failed "adoptNode": root is disposed.')
    inj_err = _make_batch_injected(c_err)
    with pytest.raises(FrameDetached, match="Frame was detached"):
        inj_err.nodes_to_caller("f1", [f"u-{i}" for i in range(5)])
    disposed_caller = {p["objectId"] for m, p in c_err.posted if p["executionContextId"] == "caller-1"}
    assert "c-u-0" in disposed_caller and "c-u-1" in disposed_caller


# ── 4. Actions fixes ────────────────────────────────────────────────────────

class _ActionHarness:
    main_frame = "main"

    def __init__(self, *, quads=None, viewport=(1280, 800), states_result=None,
                 hit="done", query_seq=None):
        self.quads = quads if quads is not None else [{
            "p1": {"x": 100.0, "y": 100.0},
            "p2": {"x": 200.0, "y": 100.0},
            "p3": {"x": 200.0, "y": 140.0},
            "p4": {"x": 100.0, "y": 140.0},
        }]
        self.viewport = viewport
        self.states_result = states_result if states_result is not None else {"ok": True}
        self.hit = hit
        self.query_seq = list(query_seq) if query_seq is not None else None
        self.scrolled: List[Any] = []
        self.states_asked: List[list] = []
        self.mouse_events: List[dict] = []

    def send(self, method: str, params=None, session=None, timeout=None):
        params = params or {}
        if method == "Page.getContentQuads":
            return {"quads": list(self.quads)}
        if method == "Page.dispatchMouseEvent":
            self.mouse_events.append(dict(params))
            if "landsOn" in params:
                return {"landing": {"type": params["type"], "landed": True, "seen": 1, "on": ""}}
        return {}

    def query_selector(self, frame, selector, strict=False):
        if self.query_seq is not None:
            nxt = self.query_seq.pop(0) if len(self.query_seq) > 1 else self.query_seq[0]
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt
        return "el-1"

    def element_state(self, frame, element, state):
        return True

    def element_states(self, frame, element, states):
        self.states_asked.append(list(states))
        return dict(self.states_result)

    def evaluate(self, frame, expr, **kw):
        return {"w": self.viewport[0], "h": self.viewport[1]}

    def check_hit_target(self, frame, element, point):
        return self.hit

    def scroll_into_view(self, frame, element, rect=None):
        self.scrolled.append((frame, element, rect))

    def call(self, frame, decl, *args, **kw):
        return "done"

    def dispose(self, frame, element):
        pass


def _make_actions(h: _ActionHarness) -> Actions:
    return Actions(h, "S1", h, h, acts=PageActs(1))


def test_wait_for_selector_retries_context_destroyed_and_formats_timeout():
    # Even for state="detached", ContextDestroyed must NOT be mistaken for element=None.
    h = _ActionHarness(query_seq=[
        ContextDestroyed("Execution context was destroyed"),
        "el-still-there",
        None,
    ])
    actions = _make_actions(h)
    assert actions.wait_for_selector("#x", state="detached", timeout=2.0) is None

    # FrameDetached propagates immediately (not retried).
    h_det = _ActionHarness(query_seq=[FrameDetached("Frame was detached")])
    with pytest.raises(FrameDetached, match="Frame was detached"):
        _make_actions(h_det).wait_for_selector("#x", state="visible", timeout=10.0)

    # Timeout prefix matches Playwright's "Timeout <N>ms exceeded. "
    h_to = _ActionHarness(query_seq=[None])
    with pytest.raises(ElementNotActionable, match=r"^Timeout 100ms exceeded\. "):
        _make_actions(h_to).wait_for_selector("#missing", state="visible", timeout=0.1)


def test_hit_target_and_action_timeout_messages():
    h = _ActionHarness(hit='<div id="cover"></div>')
    actions = _make_actions(h)
    with pytest.raises(ElementNotActionable) as exc:
        actions.click("#btn", timeout=0.1)
    text = str(exc.value)
    assert text.startswith("Timeout 100ms exceeded.\n"), text
    assert '<div id="cover"></div> intercepts pointer events' in text, text


def test_scroll_none_respects_viewport_without_scrolling():
    # 1. Inside viewport -> clicks without scrolling.
    h_in = _ActionHarness()
    _make_actions(h_in).click("#in", timeout=1.0, scroll="none")
    assert h_in.scrolled == []
    assert any(ev["type"] == "mousedown" for ev in h_in.mouse_events)

    # 2. Outside viewport with force=False -> does NOT scroll, times out cleanly (no infinite loop).
    offscreen = [{
        "p1": {"x": 100.0, "y": 2000.0},
        "p2": {"x": 200.0, "y": 2000.0},
        "p3": {"x": 200.0, "y": 2040.0},
        "p4": {"x": 100.0, "y": 2040.0},
    }]
    h_out = _ActionHarness(quads=offscreen)
    with pytest.raises(ElementNotActionable) as exc:
        _make_actions(h_out).click("#out", timeout=0.1, scroll="none")
    assert h_out.scrolled == []
    assert str(exc.value).startswith("Timeout 100ms exceeded.\n")
    assert "element is outside of the viewport" in str(exc.value)

    # 3. Outside viewport with force=True -> fails immediately without scrolling.
    h_force = _ActionHarness(quads=offscreen)
    with pytest.raises(EvaluationError, match="Element is outside of the viewport"):
        _make_actions(h_force).click("#out", timeout=5.0, scroll="none", force=True)
    assert h_force.scrolled == []


def test_fill_checks_non_inert_and_reports_element_is_inert():
    h = _ActionHarness(states_result={"ok": False, "missing": "non-inert"})
    actions = _make_actions(h)
    with pytest.raises(ElementNotActionable) as exc:
        actions.fill("#field", "abc", timeout=0.1)
    assert "non-inert" in h.states_asked[0]
    assert "element is inert" in str(exc.value)


def test_force_click_requires_non_empty_quad_for_br_and_display_none():
    # display:none -> quads=[]
    h_none = _ActionHarness(quads=[])
    with pytest.raises(EvaluationError, match="Element is not visible"):
        _make_actions(h_none).click("#hidden", timeout=5.0, force=True)

    # <br> -> 0-width degenerate quad (area == 0)
    br_quad = [{
        "p1": {"x": 8.0, "y": 8.0},
        "p2": {"x": 8.0, "y": 8.0},
        "p3": {"x": 8.0, "y": 26.0},
        "p4": {"x": 8.0, "y": 26.0},
    }]
    h_br = _ActionHarness(quads=br_quad)
    with pytest.raises(EvaluationError, match="Element is not visible"):
        _make_actions(h_br).click("br", timeout=5.0, force=True)

    # force=False preserves both "Element is not visible" and "no quad"
    with pytest.raises(ElementNotActionable, match="no quad") as exc:
        _make_actions(_ActionHarness(quads=[])).click("#hidden", timeout=0.1)
    assert "Element is not visible" in str(exc.value)

    # Multi-quad inline element skips degenerate first quad and clicks the visible second quad
    h_multi = _ActionHarness(quads=[
        br_quad[0],
        {
            "p1": {"x": 40.0, "y": 50.0},
            "p2": {"x": 60.0, "y": 50.0},
            "p3": {"x": 60.0, "y": 70.0},
            "p4": {"x": 40.0, "y": 70.0},
        },
    ])
    pt = _make_actions(h_multi).click("#inline", timeout=1.0, force=True)
    assert pt == (50.0, 60.0)


# ── 5. Synced 1.66.1 injected.js checks ─────────────────────────────────────

def test_synced_injected_js_supports_166_features_and_preserves_stealth_patches():
    assert NODE, "node is required"
    bundle = pathlib.Path(__import__("invisible_core.juggler.injected", fromlist=["_SOURCE"])._SOURCE)
    driver = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const mod = {};
new Function("module", src)(mod);
const InjectedScript = mod.exports.InjectedScript();
const NodeConst = { ELEMENT_NODE: 1, TEXT_NODE: 3, COMMENT_NODE: 8, DOCUMENT_NODE: 9, DOCUMENT_FRAGMENT_NODE: 11 };
class FakeElement {}
FakeElement.prototype.checkVisibility = () => true;
const doc = {
  nodeType: 9, title: "Hello", location: { href: "https://example.test/" },
  body: null, documentElement: null, defaultView: null,
  getRootNode() { return doc; }, querySelectorAll() { return []; },
};
const win = {
  document: doc,
  Node: Object.assign(class Node {}, NodeConst),
  Element: FakeElement, HTMLElement: class HTMLElement extends FakeElement {},
  ShadowRoot: class ShadowRoot {}, DocumentFragment: class DocumentFragment {},
  getComputedStyle: () => ({ display: "block", visibility: "visible", opacity: "1", getPropertyValue: () => "" }),
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (cb) => setTimeout(() => cb(0), 0), cancelAnimationFrame: () => {},
  requestIdleCallback: (cb) => setTimeout(() => cb({ timeRemaining: () => 0 }), 0), cancelIdleCallback: () => {},
  performance: { now: () => 0 }, Intl, Date, AbortSignal,
  navigator: { userAgent: "t", platform: "Win32", maxTouchPoints: 0 },
  location: doc.location, eval: () => {},
};
doc.defaultView = win;
globalThis.Node = win.Node;
globalThis.Element = win.Element;
globalThis.getComputedStyle = win.getComputedStyle;
function mk(tag, attrs = {}, parent = null) {
  return {
    nodeName: tag.toUpperCase(), localName: tag.toLowerCase(), nodeType: 1,
    isConnected: true, parentElement: parent, parentNode: parent, ownerDocument: doc,
    childNodes: [], style: {}, attributes: [],
    hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
    getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
    getBoundingClientRect: () => ({ x: 0, y: 0, width: 80, height: 20, top: 0, left: 0, right: 80, bottom: 20 }),
    getRootNode: () => doc, matches: () => false, closest: () => null, focus: () => {},
    dispatchEvent: () => { throw new Error("untrusted dispatch"); },
    querySelectorAll: () => [],
  };
}
const inj = new InjectedScript(win, {
  isUnderTest: false, sdkLanguage: "python", testIdAttributeName: "data-testid",
  stableRafCount: 1, browserName: "firefox", shouldPrependErrorPrefix: false,
  isUtilityWorld: true, customEngines: [],
});
const host = mk("div", { inert: "" });
const shadow = { nodeType: 11, host, parentNode: null };
const inner = mk("input", {}, null);
inner.parentNode = shadow;
const color = mk("input", {});
color.type = "color";
(async () => {
  const out = {
    visible2Arg: inj.elementState(mk("button"), "visible"),
    inertShadow: inj.elementState(inner, "non-inert"),
    anyFrameLocator: inj.utils.asLocator("python", "internal:control=any-frame >> div"),
    fillColor: inj.fill(color, " #ABCDEF "),
    expectMissingHidden: await inj.expect(undefined, { expression: "to.be.hidden", isNot: false }, []),
    expectMissingVisible: await inj.expect(undefined, { expression: "to.be.visible", isNot: false }, []),
  };
  process.stdout.write(JSON.stringify(out));
})();
"""
    done = subprocess.run([NODE, "-e", driver, str(bundle)], capture_output=True, text=True, check=True, timeout=30)
    res = json.loads(done.stdout)
    assert res["visible2Arg"] == {"matches": True, "received": "visible"}
    assert res["inertShadow"] == {"matches": False, "received": "inert"}
    assert "locator(" in res["anyFrameLocator"] and "div" in res["anyFrameLocator"]
    assert res["fillColor"] == {"setUserInput": "#abcdef"}
    assert res["expectMissingHidden"]["matches"] is True
    assert res["expectMissingVisible"]["matches"] is False
    assert res["expectMissingVisible"]["missingReceived"] is True


# ── 6. Unnamed cookies pref ─────────────────────────────────────────────────

def test_valueless_cookie_pref_is_false_by_default_and_overridable():
    profile = generate_profile(42)
    prefs = translate_profile_to_prefs(profile, timezone="America/New_York")
    assert prefs["network.cookie.valueless_cookie"] is False
    composed = compose_session_prefs(profile, timezone="America/New_York").prefs
    assert composed["network.cookie.valueless_cookie"] is False
    overridden = translate_profile_to_prefs(
        profile, timezone="America/New_York",
        extra_prefs={"network.cookie.valueless_cookie": True},
    )
    assert overridden["network.cookie.valueless_cookie"] is True
