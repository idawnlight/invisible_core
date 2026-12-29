"""The injected script, called from Python.

⛔ THIS MODULE REIMPLEMENTS NOTHING, and the reason is that it could not:
selector engines and actionability work on the DOM, and Python is not in
the page. JavaScript stays JavaScript; this file only handles loading it
into the right world and calling it.

THE THREE WORLDS, which are the reason for this entire file.

- The UTILITY world sees the DOM **through an Xray**: inside it
  `addEventListener`, `textContent` and `querySelector` are the NATIVE ones,
  not the ones the site may have replaced, and nothing the site added exists.
  Everything this package does on its own account runs there: selectors,
  actionability, reads. On 2026-08-27 two spots that used the wrong world
  produced 13 listeners plus one `textContent` read for every
  `bounding_box()`: see `31-client-fork.md` §3.9 and §3.10.
- The CALLER's world is where the caller's own code runs (`page.evaluate`,
  `execute_script`, `waitForFunction`, `set_content`) [B322]. It has the
  page's principal and sees the page through HYBRID Xrays: a name the
  standard defines is the native one, every other name is the page's. So
  `window.__NEXT_DATA__`, `el.__vue__` and the page's functions answer as
  the page defined them, while `document.querySelector` is the native method
  even when the page wrapped it to count who calls it. Until firefox-49 this
  code ran in the page's own realm, and a Cloudflare challenge that wraps
  `querySelector` refused the clearance of a session whose evaluate had
  looked up its token field, 11 pairs out of 11.
- The MAIN world is the page's own realm. Nothing of this package runs there:
  only what the page must see, the callers' init scripts and bindings.

**Rule: this file works in the utility world, and in the caller's world only
for the caller's code.**

HOW THEY ARE CREATED. There is no "create a world" command: you send
`Page.setInitScripts` with an **empty** script and a `worldName`, and
Juggler announces the context with `Runtime.executionContextCreated`,
whose `auxData.name` carries that name; `worldKind` says what kind of world
the name is ('caller' for the caller's, the utility one by default).
⛔ The names are not the upstream ones: our fork renamed the utility world's
because it used to travel on the page's window (`31-client-fork.md` §3.5).
Changing one here without changing it there breaks the hookup silently.
"""
from __future__ import annotations

import json
import pathlib
import threading
from collections import OrderedDict
from typing import Any, Optional

from .connection import Connection, ProtocolError, ReplyTimeout, TargetClosedError
from .deadline import Deadline

#: ⛔ Must stay equal to the driver's `UTILITY_WORLD_NAME` and to the name
#: that `31-client-fork.md` §3.5 declares. This is not a cosmetic detail:
#: it is the key that identifies the right context in
#: `executionContextCreated`.
UTILITY_WORLD = "__ctx_aux__"

#: The caller's world [B322], declared with `worldKind: 'caller'` (Juggler's
#: `content/FrameTree.js`, `_createGlobal`). Needs firefox-49.
CALLER_WORLD = "__ctx_caller__"

_SOURCE = pathlib.Path(__file__).with_name("injected.js")


class EvaluationError(RuntimeError):
    """The JavaScript raised. Carries the PAGE's text and stack."""


class FrameDetached(RuntimeError):
    """The frame a command was aimed at left the page: its iframe element was removed, or its process ended.

    The text is Playwright's own, "Frame was detached", and so is the way it ends a call: at once. A frame that
    left has no next world, so a wait for one can only run out its bound; this ends it at the detach instead.

    ⛔ NOT A `ContextDestroyed`, AND THAT IS THE POINT. `ContextDestroyed` says the frame's world went and the
    frame's NEXT world is worth waiting for (`in_current_world` asks again); a detached frame has none, so this one
    is final and nothing asks again."""


#: How many detached frame ids are remembered. A frame id is unique for the life of the page, so the set only
#: has to hold the ids a call can still be aimed at; the oldest go first.
_GONE_LIMIT = 4096


class ContextDestroyed(RuntimeError):
    """The execution context a command was aimed at went away before the
    command answered: the frame navigated, or its document was replaced.

    ⛔ NOT AN `EvaluationError`, which says the page's JavaScript raised, and
    the clients translate the two differently: a selector query that raised is
    an invalid selector to Selenium and Puppeteer, a vanished world is a stale
    element or a navigation.

    ⛔ AND IT DOES NOT SAY WHETHER THE COMMAND RAN. The engine answers it in
    two shapes. `Failed to find execution context with id` is its check before
    running anything (`Runtime.js`, `findExecutionContext`), but that is ALSO
    the answer to a command that ran: Juggler's channel sends every message
    still waiting for its answer again to the document that replaces the one it
    went to (`SimpleChannel._markAsReady`), and the new document refuses an id
    it does not have. Measured on firefox-41: a call waiting on a promise when
    its page navigated came back that way after 1.03 s. `Execution context was
    destroyed!` is the other shape, a call waiting on a promise whose context
    the engine destroyed under it (`Runtime.destroyExecutionContext`). Until
    41.38.0 this docstring said a refused command never ran, and the clients
    sent the caller's own code again on that word: a script that awaited across
    a navigation ran twice ([B285]). Every original answers both shapes the
    same way and none sends the code again: Playwright raises "Execution context
    was destroyed, most likely because of a navigation", pyppeteer raises
    `NetworkError`, Marionette returns null for `executeScript`.

    The text is Playwright's, and so is the reason for a type: until 41.36.0
    this arrived as the engine's raw text, which nothing above recognised, and a
    read right after a `goto` on a page that replaces itself failed with it (5
    in 5 on a local page that calls `location.replace` from its `<head>`).
    """


#: The engine's two answers for a context that went away under a command: the
#: refusal of an id it does not have, and the rejection of a call that was
#: waiting on a promise when its context was destroyed.
_CONTEXT_GONE = (
    "Failed to find execution context with id",
    "Execution context was destroyed!",
    "evaluation terminated",
    "Cannot find context with specified id",
    "Inspected target navigated or closed",
)

def js_truthy(remote: dict) -> bool:
    """JavaScript's ToBoolean of a value the engine returned BY REFERENCE.

    A poll asks whether the caller's predicate is truthy, and the answer has to
    be the page's: `wait_for_function(() => document.querySelector('#x'))`
    ends when the element exists. Judged on the value serialized to Python it
    never ended, because a node does not serialize to anything truthy ([B323]),
    and NaN came back as a float Python calls true. The engine's RemoteObject
    (`juggler/content/Runtime.js` `_createRemoteObject`) is a finite shape:

      - an object or a symbol carries `objectId`, and every object is truthy
        except `document.all`, whose `typeof` (the `type` field) is
        'undefined';
      - NaN, -0, Infinity and -Infinity travel as `unserializableValue`, and
        only the two infinities are truthy;
      - everything else is `value` (absent for undefined), where booleans,
        finite numbers and strings are truthy exactly as in Python.
    """
    if "objectId" in remote:
        return remote.get("type") != "undefined"
    if "unserializableValue" in remote:
        return remote["unserializableValue"] in ("Infinity", "-Infinity")
    return bool(remote.get("value"))


#: The element reads, each a function of `(injected, el, ...args)`, in ONE
#: table: a read on a handle (`read`) and a read on a selector (`read_match`)
#: run the same text, so the two cannot drift.
#:
#: ⛔ Every read goes through the UTILITY world, hence through the Xray. The
#: same lines run in the page's own world would be accountable to a site that
#: wrapped the accessor, the defect measured in §3.9 and §3.10 of
#: `31-client-fork.md`.
_READS = {
    "textContent": "(injected, el) => el.textContent || ''",
    "innerText": (
        "(injected, el) => {"
        "  if (!el || el.nodeType !== 1"
        "      || el.namespaceURI !== 'http://www.w3.org/1999/xhtml')"
        "    throw new Error('Node is not an HTMLElement');"
        "  return el.innerText; }"),
    "innerHTML": "(injected, el) => el.innerHTML",
    # ⛔ Only valid on input, textarea and select: on a div it would silently
    # return `undefined`, so it REFUSES instead.
    "inputValue": (
        "(injected, el) => {"
        "  const e = injected.retarget(el, 'follow-label');"
        "  const n = e && e.nodeName.toLowerCase();"
        "  if (n !== 'input' && n !== 'textarea' && n !== 'select')"
        "    throw new Error('Node is not an <input>, <textarea> or <select> element');"
        "  return e.value; }"),
    # ⛔ An ABSENT attribute must come back as `None`, not as the empty string:
    # an empty value and an absence are two different things.
    "attribute": "(injected, el, n) => el.getAttribute(n)",
    "state": "(injected, el, s) => injected.elementState(el, s)",
    # ⛔ In the utility world like every other read, which matters more here
    # than anywhere: it walks the whole subtree and reads a role, a name and
    # a description off every node.
    "ariaSnapshot": "(injected, el, o) => injected.ariaSnapshot(el, o)",
}

#: Utility-world Xray-safe check: is `el` (or `rect` inside `el`'s border box)
#: clipped by any overflow-clipping ancestor container (including across shadow
#: roots), excluding the document root / scrolling element itself?
#: Stops ancestor clipping checks across `position: fixed` boundaries unless an
#: ancestor establishes a fixed-position containing block via
#: `transform`/`filter`/`perspective`/`contain`.
_CLIPPED_BY_SCROLL_CONTAINER_JS = (
    "(el, rect) => {"
    "  const node = el && el.nodeType === 1 ? el : el && el.parentElement;"
    "  if (!node || !node.isConnected) return false;"
    "  const doc = node.ownerDocument;"
    "  const win = doc && doc.defaultView;"
    "  if (!win) return false;"
    "  const box = node.getBoundingClientRect();"
    "  if (!box || (box.width === 0 && box.height === 0)) return false;"
    "  const r = rect ? {"
    "    left: box.left + rect.x,"
    "    top: box.top + rect.y,"
    "    right: box.left + rect.x + (rect.width || 0),"
    "    bottom: box.top + rect.y + (rect.height || 0),"
    "  } : {"
    "    left: box.left + box.width / 2,"
    "    top: box.top + box.height / 2,"
    "    right: box.left + box.width / 2,"
    "    bottom: box.top + box.height / 2,"
    "  };"
    "  const rootEl = doc.documentElement;"
    "  const scrollingEl = doc.scrollingElement;"
    "  const clip = new Set(['auto', 'scroll', 'hidden', 'clip']);"
    "  const parentOf = (n) => {"
    "    if (n.assignedSlot) return n.assignedSlot;"
    "    if (n.parentElement) return n.parentElement;"
    "    const root = typeof n.getRootNode === 'function' ? n.getRootNode() : null;"
    "    return root && root !== doc && root.host ? root.host : null;"
    "  };"
    "  const isFixedCB = (st) => {"
    "    if (!st) return false;"
    "    if (st.transform && st.transform !== 'none') return true;"
    "    if (st.filter && st.filter !== 'none') return true;"
    "    if (st.perspective && st.perspective !== 'none') return true;"
    "    if (st.contain && /\\b(paint|layout|strict|content)\\b/.test(st.contain)) return true;"
    "    return false;"
    "  };"
    "  const EPS = 0.5;"
    "  const nodeSt = win.getComputedStyle(node);"
    "  let seekingFixedCB = !!(nodeSt && nodeSt.position === 'fixed');"
    "  for (let anc = parentOf(node); anc; anc = parentOf(anc)) {"
    "    if (anc === rootEl || anc === scrollingEl) break;"
    "    const st = win.getComputedStyle(anc);"
    "    if (!st || st.display === 'contents') continue;"
    "    if (seekingFixedCB) {"
    "      if (!isFixedCB(st)) continue;"
    "      seekingFixedCB = false;"
    "    }"
    "    const cx = clip.has(st.overflowX);"
    "    const cy = clip.has(st.overflowY);"
    "    if (cx || cy) {"
    "      const b = anc.getBoundingClientRect();"
    "      if (cx) {"
    "        const cl = b.left + (anc.clientLeft || 0);"
    "        if (r.left < cl - EPS || r.right > cl + anc.clientWidth + EPS) return true;"
    "      }"
    "      if (cy) {"
    "        const ct = b.top + (anc.clientTop || 0);"
    "        if (r.top < ct - EPS || r.bottom > ct + anc.clientHeight + EPS) return true;"
    "      }"
    "    }"
    "    if (st.position === 'fixed') seekingFixedCB = true;"
    "  }"
    "  return false;"
    "}"
)

#: Utility-world Xray-safe fallback for engines whose `Page.scrollIntoViewIfNeeded`
#: only checks the frame viewport and misses elements clipped by an overflow
#: ancestor container. Leaves unclipped elements untouched.
_SCROLL_CLIPPED_INTO_VIEW_JS = (
    "(el, rect) => {"
    "  const node = el && el.nodeType === 1 ? el : el && el.parentElement;"
    "  if (!node || !node.isConnected) return false;"
    "  const doc = node.ownerDocument;"
    "  const win = doc && doc.defaultView;"
    "  if (!win) return false;"
    "  const rootEl = doc.documentElement;"
    "  const scrollingEl = doc.scrollingElement;"
    "  const clip = new Set(['auto', 'scroll', 'hidden', 'clip']);"
    "  const parentOf = (n) => {"
    "    if (n.assignedSlot) return n.assignedSlot;"
    "    if (n.parentElement) return n.parentElement;"
    "    const root = typeof n.getRootNode === 'function' ? n.getRootNode() : null;"
    "    return root && root !== doc && root.host ? root.host : null;"
    "  };"
    "  const isFixedCB = (st) => {"
    "    if (!st) return false;"
    "    if (st.transform && st.transform !== 'none') return true;"
    "    if (st.filter && st.filter !== 'none') return true;"
    "    if (st.perspective && st.perspective !== 'none') return true;"
    "    if (st.contain && /\\b(paint|layout|strict|content)\\b/.test(st.contain)) return true;"
    "    return false;"
    "  };"
    "  const EPS = 0.5;"
    "  const isClipped = () => {"
    "    const box = node.getBoundingClientRect();"
    "    if (!box || (box.width === 0 && box.height === 0)) return false;"
    "    const r = rect ? {"
    "      left: box.left + rect.x,"
    "      top: box.top + rect.y,"
    "      right: box.left + rect.x + (rect.width || 0),"
    "      bottom: box.top + rect.y + (rect.height || 0),"
    "    } : {"
    "      left: box.left + box.width / 2,"
    "      top: box.top + box.height / 2,"
    "      right: box.left + box.width / 2,"
    "      bottom: box.top + box.height / 2,"
    "    };"
    "    const nodeSt = win.getComputedStyle(node);"
    "    let seekingFixedCB = !!(nodeSt && nodeSt.position === 'fixed');"
    "    for (let anc = parentOf(node); anc; anc = parentOf(anc)) {"
    "      if (anc === rootEl || anc === scrollingEl) break;"
    "      const st = win.getComputedStyle(anc);"
    "      if (!st || st.display === 'contents') continue;"
    "      if (seekingFixedCB) {"
    "        if (!isFixedCB(st)) continue;"
    "        seekingFixedCB = false;"
    "      }"
    "      const cx = clip.has(st.overflowX);"
    "      const cy = clip.has(st.overflowY);"
    "      if (cx || cy) {"
    "        const b = anc.getBoundingClientRect();"
    "        if (cx) {"
    "          const cl = b.left + (anc.clientLeft || 0);"
    "          if (r.left < cl - EPS || r.right > cl + anc.clientWidth + EPS) return true;"
    "        }"
    "        if (cy) {"
    "          const ct = b.top + (anc.clientTop || 0);"
    "          if (r.top < ct - EPS || r.bottom > ct + anc.clientHeight + EPS) return true;"
    "        }"
    "      }"
    "      if (st.position === 'fixed') seekingFixedCB = true;"
    "    }"
    "    return false;"
    "  };"
    "  if (!isClipped()) return false;"
    "  node.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});"
    "  if (rect) {"
    "    const nodeSt = win.getComputedStyle(node);"
    "    let seekingFixedCB = !!(nodeSt && nodeSt.position === 'fixed');"
    "    for (let anc = parentOf(node); anc; anc = parentOf(anc)) {"
    "      if (anc === rootEl || anc === scrollingEl) break;"
    "      const st = win.getComputedStyle(anc);"
    "      if (!st || st.display === 'contents') continue;"
    "      if (seekingFixedCB) {"
    "        if (!isFixedCB(st)) continue;"
    "        seekingFixedCB = false;"
    "      }"
    "      const cx = clip.has(st.overflowX);"
    "      const cy = clip.has(st.overflowY);"
    "      if (!cx && !cy) continue;"
    "      const cur = node.getBoundingClientRect();"
    "      if (!cur) break;"
    "      const t = {"
    "        left: cur.left + rect.x,"
    "        top: cur.top + rect.y,"
    "        right: cur.left + rect.x + (rect.width || 0),"
    "        bottom: cur.top + rect.y + (rect.height || 0),"
    "      };"
    "      const b = anc.getBoundingClientRect();"
    "      const cl = b.left + (anc.clientLeft || 0);"
    "      const ct = b.top + (anc.clientTop || 0);"
    "      const dx = cx && (t.left < cl - EPS || t.right > cl + anc.clientWidth + EPS)"
    "        ? (t.left + t.right) / 2 - (cl + anc.clientWidth / 2) : 0;"
    "      const dy = cy && (t.top < ct - EPS || t.bottom > ct + anc.clientHeight + EPS)"
    "        ? (t.top + t.bottom) / 2 - (ct + anc.clientHeight / 2) : 0;"
    "      if ((dx || dy) && typeof anc.scrollBy === 'function')"
    "        anc.scrollBy({left: dx, top: dy, behavior: 'instant'});"
    "      if (st.position === 'fixed') seekingFixedCB = true;"
    "    }"
    "  }"
    "  return true;"
    "}"
)

#: Utility-world Xray-safe delta from an element's border quad to its padding
#: quad in its own frame's CSS pixels. Uses Gecko's native `getBoxQuads` when
#: available (handles CSS transforms & rotations), falling back to border widths.
_PADDING_QUAD_DELTA_JS = (
    "(el) => {"
    "  const node = el && el.nodeType === 1 ? el : el && el.parentElement;"
    "  if (!node || !node.isConnected) return null;"
    "  if (typeof node.getBoxQuads === 'function') {"
    "    const bq = node.getBoxQuads({box: 'border'});"
    "    const pq = node.getBoxQuads({box: 'padding'});"
    "    if (bq && bq.length && pq && pq.length) {"
    "      const b = bq[0], p = pq[0];"
    "      return {"
    "        dp1x: p.p1.x - b.p1.x, dp1y: p.p1.y - b.p1.y,"
    "        dp2x: p.p2.x - b.p2.x, dp2y: p.p2.y - b.p2.y,"
    "        dp3x: p.p3.x - b.p3.x, dp3y: p.p3.y - b.p3.y,"
    "        dp4x: p.p4.x - b.p4.x, dp4y: p.p4.y - b.p4.y,"
    "      };"
    "    }"
    "  }"
    "  const doc = node.ownerDocument;"
    "  const win = doc && doc.defaultView;"
    "  const st = win && win.getComputedStyle ? win.getComputedStyle(node) : null;"
    "  const bl = node.clientLeft || (st ? parseFloat(st.borderLeftWidth) || 0 : 0);"
    "  const bt = node.clientTop || (st ? parseFloat(st.borderTopWidth) || 0 : 0);"
    "  const br = st ? parseFloat(st.borderRightWidth) || 0 : 0;"
    "  const bb = st ? parseFloat(st.borderBottomWidth) || 0 : 0;"
    "  return {"
    "    dp1x: bl, dp1y: bt,"
    "    dp2x: -br, dp2y: bt,"
    "    dp3x: -br, dp3y: -bb,"
    "    dp4x: bl, dp4y: -bb,"
    "  };"
    "}"
)


class InjectedScript:
    """One `InjectedScript` per frame, in the utility world."""

    _crashed = False
    _quads_box_supported: Optional[bool] = None

    def __init__(self, connection, session: str):
        self.c = connection
        self.session = session
        #: (frameId, worldName) -> executionContextId
        self.contexts: dict = {}
        #: Notified when a context is born: a wait for a frame's world sleeps
        #: on it until the event that makes the world, not in turns.
        self._contexts_changed = threading.Condition()
        #: The frames the engine said are detached (`Page.frameDetached`), oldest first, until announced again.
        #: Guarded by `_contexts_changed`, which a detach notifies: a wait for a world of a frame that left ends
        #: on it (`_world`).
        self._gone: "OrderedDict[str, None]" = OrderedDict()
        #: Set on Page.crashed so waits for execution contexts end immediately with TargetClosedError("Page crashed").
        self._crashed = False
        #: frameId -> (executionContextId it was built in, objectId)
        #:
        #: ⛔ THE CONTEXT IS PART OF THE KEY, AND IT IS NOT BOOKKEEPING: it is
        #: what makes a stale handle impossible to use instead of merely
        #: unlikely. An objectId means nothing on its own - the engine looks it
        #: up in the worlds the frame has NOW - so a handle is only the handle
        #: for as long as the world it was minted in is still the frame's
        #: utility world. Storing the pair lets `handle()` ask that question
        #: directly; storing the objectId alone left it to be inferred from the
        #: destruction events arriving complete and in order, and they do not.
        #:
        #: Measured 2026-09-16 on a back forward cache restore: the engine
        #: destroyed contexts id-16 and id-17, which this client had never been
        #: told about - it believed the frame's worlds were id-14 and id-15 -
        #: so no entry matched, nothing was dropped, and the next locator sent
        #: an objectId minted in id-15 to a frame whose worlds were now id-20
        #: and id-21. `Cannot find object with id`, while `evaluate()` kept
        #: working because it resolves the context afresh every time.
        #:
        #: ⛔ THE QUESTION IS ONLY AS GOOD AS THE IDS, and they have to name
        #: one world for the whole session. Until firefox-53 the engine counted
        #: them per content process, so a page that moved to another process
        #: got its worlds named as the old ones, in the same order: the cached
        #: id-8 matched the new id-8 and the old script (id-10) was sent to it
        #: for good (measured 2026-10-24 on a page served with
        #: Cross-Origin-Opener-Policy and Cross-Origin-Embedder-Policy). The
        #: engine now draws them unique per session (juggler Runtime.js
        #: `generateId`), which is what makes this comparison an answer.
        self._handle: dict = {}
        #: The caller's own init scripts, in the order they were added. Kept
        #: here because this object is the one that owns the engine's init
        #: script list - see `_push_scripts`.
        self._init_scripts: list = []
        #: Held while the list changes AND while it is sent: the command
        #: replaces the engine's list, so two changes sent in the other order
        #: would leave the engine with the first one's list.
        self._scripts_lock = threading.Lock()
        #: Whether the engine's `Page.getContentQuads` accepts the optional
        #: `box` parameter (Chromium CDP bridge and S7 Firefox do; sealed r2
        #: Firefox refuses undeclared fields via closed-world `checkScheme`).
        self._quads_box_supported: Optional[bool] = None
        # ⛔ Registered on the connection's list, never chained onto whoever
        # was there before: see the note in `Connection._listeners`.
        connection.add_listener(self._route)

    def _route(self, method: str, params: dict,
               event_session: Optional[str]) -> None:
        if event_session == self.session:
            self._on_event(method, params)

    def detach(self) -> None:
        """Stop listening. Called when the page this belongs to goes away."""
        self.c.remove_listener(self._route)

    def clear_crashed(self) -> None:
        """Clear the crashed flag when a recovery navigation starts or commits."""
        with self._contexts_changed:
            self._crashed = False
            self._contexts_changed.notify_all()

    def _on_frame_detached(self, frame_id: Optional[str]) -> None:
        """The frame left: what this holds of it goes, and every wait for one of its worlds ends."""
        if frame_id is None:
            return
        with self._contexts_changed:
            self._gone[frame_id] = None
            self._gone.move_to_end(frame_id)
            while len(self._gone) > _GONE_LIMIT:
                self._gone.popitem(last=False)
            for key in [k for k in self.contexts if k[0] == frame_id]:
                self.contexts.pop(key, None)
            self._contexts_changed.notify_all()
        self._handle.pop(frame_id, None)

    def _on_event(self, method: str, p: dict) -> None:
        if method == "Runtime.executionContextCreated":
            aux = p.get("auxData") or {}
            with self._contexts_changed:
                self._crashed = False
                self.contexts[(aux.get("frameId"), aux.get("name") or "")] = \
                    p["executionContextId"]
                self._contexts_changed.notify_all()
        elif method == "Page.crashed":
            with self._contexts_changed:
                self._crashed = True
                self._contexts_changed.notify_all()
        elif method == "Page.frameAttached":
            # The same id announced again (the iframe of a crashed process navigates anew) is a frame again.
            with self._contexts_changed:
                self._gone.pop(p.get("frameId"), None)
        elif method == "Page.frameDetached":
            self._on_frame_detached(p.get("frameId"))
        elif method == "Runtime.executionContextDestroyed":
            dead = p["executionContextId"]
            for k in [k for k, v in self.contexts.items() if v == dead]:
                self.contexts.pop(k, None)
            # ⛔ NOTHING IS DISCARDED HERE ANY MORE, and that is the fix rather
            # than an omission. This used to drop a frame's handle when the
            # frame's utility world had just left `contexts`, which is right
            # only while every destruction is announced with an id this client
            # already knows. On a back forward cache restore it is not: the
            # engine destroys the worlds of the document it is leaving, and
            # those can be worlds this client was never told were created, so
            # no entry matched and the handle survived its world.
            #
            # `handle()` now asks the question directly instead, which cannot
            # be wrong: a handle is usable exactly while the context it was
            # minted in is still the frame's utility context. Whether an event
            # arrived stops mattering.
        elif method == "Runtime.executionContextsCleared":
            # Every world of the page is gone; the ones it still has are
            # announced again right after (`_reportExecutionContexts` in
            # PageAgent.js: "after the client drops the ones it held"). Sent
            # when the page moves to another content process and when a
            # document comes back from the back forward cache. Not handled
            # until firefox-53, so the dead ids stayed here until a creation
            # overwrote them and the worlds of frames that did not come back
            # stayed for good.
            self.contexts.clear()

    # ── the world ───────────────────────────────────────────────────────────
    def install(self) -> None:
        """Creates the utility world. An EMPTY script is enough: what
        matters is the `worldName`, which is the only thing that makes
        the context come into being."""
        with self._scripts_lock:
            self._push_scripts()

    def _push_scripts(self) -> None:
        """Send the WHOLE list, because the command replaces it.

        ⛔ ONE PLACE OWNS THIS LIST. `Page.setInitScripts` takes the complete
        set and replaces whatever was there, so a second caller that sends only
        its own script deletes the utility world - and the utility world is
        what every selector, every actionability check and every evaluation in
        this package runs in. The failure would not look like a lost init
        script: it would look like the browser having no DOM.
        """
        scripts = [{"script": "", "worldName": UTILITY_WORLD},
                   {"script": "", "worldName": CALLER_WORLD,
                    "worldKind": "caller"}]
        scripts += [{"script": s} for s in self._init_scripts]
        self.c.send("Page.setInitScripts", {"scripts": scripts},
                    session=self.session)

    def add_init_script(self, source: str) -> None:
        """A script the caller wants run before anything on every document.

        ⛔ APPENDED, never replacing. Playwright's `add_init_script` is
        cumulative by contract - callers add a stub, then another - and the
        engine's command is not, so the accumulation has to live here.

        ⛔ IN THE MAIN WORLD, with no `worldName`. The point of a caller's
        init script is to be seen BY THE PAGE; putting it in the utility world
        would run it behind the Xray, where the page cannot see anything it
        defines, and the call would succeed while doing nothing observable.
        """
        with self._scripts_lock:
            self._init_scripts.append(source)
            self._push_scripts()

    def remove_init_script(self, source: str) -> None:
        """Undo one. Removes ONE occurrence, not every copy.

        ⛔ The same source added twice is two scripts by Playwright's
        contract, and disposing one handle must leave the other alive.
        """
        with self._scripts_lock:
            if source in self._init_scripts:
                self._init_scripts.remove(source)
                self._push_scripts()

    def _classify_protocol_error(self, method: str, params: dict,
                                 exc: ProtocolError) -> None:
        msg = str(exc)
        if "is disposed." in msg:
            context = params.get("executionContextId")
            if context is not None:
                self._forget_context(context)
            raise FrameDetached("Frame was detached") from exc
        if not any(shape in msg for shape in _CONTEXT_GONE):
            raise exc
        context = params.get("executionContextId")
        self._forget_context(context)
        raise ContextDestroyed(
            "Execution context was destroyed, most likely because of a "
            "navigation (%s, context %s)" % (method, context)) from exc

    def _send_in(self, method: str, params: dict, *,
                 timeout: Optional[float]) -> Any:
        """Every command aimed at ONE execution context goes through here.

        ⛔ ONE PLACE KNOWS WHAT A VANISHED CONTEXT LOOKS LIKE. The id was read
        a moment ago and the frame may have navigated since; the engine then
        answers in one of the two shapes of `_CONTEXT_GONE`. Either becomes
        `ContextDestroyed`, and the dead id leaves the registry at once: its
        `executionContextDestroyed` can arrive after this answer, and until it
        does the registry would hand the same dead id to the next caller.
        Whether the command ran is NOT known here (see `ContextDestroyed`).
        """
        try:
            return self.c.send(method, params, session=self.session,
                               timeout=timeout)
        except ReplyTimeout:
            raise
        except ProtocolError as exc:
            self._classify_protocol_error(method, params, exc)

    def _forget_context(self, context: Any) -> None:
        for k in [k for k, v in self.contexts.items() if v == context]:
            self.contexts.pop(k, None)
        for f in [f for f, (c, _) in self._handle.items() if c == context]:
            self._handle.pop(f, None)

    def in_current_world(self, attempt, *, timeout: Optional[float]) -> Any:
        """Run `attempt(deadline)`, and again in the frame's CURRENT world if
        the one it was aimed at has gone, until it answers or the caller's
        time is up.

        ⛔ THE ONE COPY OF THIS RULE. Until 41.37.0 each client carried its own
        loop (`_bridge.across_navigation` in invisible_selenium and in
        invisible_puppeteer, the same twenty lines); a client's `attempt`
        reads the world itself (`caller_context`, `context_id`), so a turn after
        a refusal waits for the frame's next world, and decides what is final
        by raising anything but `ContextDestroyed`.

        ⛔ ONLY FOR A COMMAND THAT IS HARMLESS TO MAKE TWICE: this package's own
        reads, which carry nothing but values. `ContextDestroyed` does not say
        whether the command ran (a command waiting on a promise when its page
        navigated is refused by the new document in the same words as one that
        never ran), so what is made again here must be a command for which
        running twice is the same as running once. NEVER THE CALLER'S CODE: a
        script with an effect ran twice that way until 41.38.0 ([B285]), and no
        original sends it again. A command carrying an element's objectId is
        not made again either: the element belonged to the world that is gone,
        and `ContextDestroyed` is the true answer for it. Each turn waits for
        the frame's next world, which `_send_in` made necessary by forgetting
        the dead one.
        """
        deadline = Deadline(timeout)
        while True:
            try:
                return attempt(deadline)
            except ContextDestroyed:
                if deadline.passed():
                    raise

    def context_id(self, frame_id: str, *, timeout: Optional[float] = 10.0) -> str:
        context = self._world(frame_id, UTILITY_WORLD, Deadline(timeout))
        if context is None:
            worlds = sorted(n for f, n in self.contexts if f == frame_id)
            raise TimeoutError(
                "the utility world (%s) has not been born for frame "
                "%s in %.0fs. Worlds seen for that frame: %s. Did "
                "you call install()?" % (UTILITY_WORLD, frame_id,
                                         timeout, worlds or "none"))
        return context

    def _world(self, frame_id: str, world: str, deadline: Deadline) -> Any:
        """The context of `world` in `frame_id`, once the engine has made it;
        None when the deadline passes first. Woken by the creation event, not
        polled.

        ⛔ A FRAME THAT LEFT HAS NO WORLD COMING, so the wait ends with
        `FrameDetached` at the detach, whether the detach came before the wait
        began or while it slept. It used to run out its whole bound (10 s) and
        answer "has not been born ... Worlds seen for that frame: none": a click
        aimed at an iframe that its page removed a moment later read the world,
        found it destroyed and waited for the next one of a frame that was gone."""
        key = (frame_id, world)
        with self._contexts_changed:
            while True:
                if self._crashed:
                    raise TargetClosedError("Page crashed")
                if frame_id in self._gone:
                    raise FrameDetached("Frame was detached: %s is not attached "
                                        "to the page" % frame_id)
                if key in self.contexts:
                    return self.contexts[key]
                if deadline.passed():
                    return None
                self._contexts_changed.wait(deadline.left())

    # ── evaluation ──────────────────────────────────────────────────────────
    def _result(self, response: dict) -> dict:
        """⛔ An exception from the page does NOT arrive as a protocol
        error: it arrives as an `exceptionDetails` field inside a
        SUCCESSFUL response. Whoever only looks at the return code reads
        `None` and moves on.

        ⛔ AND THE FIELD CAN BE EMPTY: IT IS ITS PRESENCE THAT SAYS SO (B291).
        Juggler answers `{exceptionDetails}` only for an exception, and for a
        promise rejected with a value that is not an Error - an Event from an
        `onerror`, a plain object - it fills `text` and `stack` from
        `e.message` and `e.stack`, both undefined, so the field arrives as
        `{}`. Until 41.39.0 that empty dict was falsy here and the rejection
        was read as a result of None, in all three clients: a script tag
        that failed to load "loaded"."""
        response = response or {}
        if "exceptionDetails" in response:
            exc = response["exceptionDetails"] or {}
            raise EvaluationError(
                "%s%s" % (exc.get("text") or exc.get("value")
                          or "the page threw or rejected with a value that is not an Error",
                          ("\n" + exc["stack"]) if exc.get("stack") else ""))
        return (response or {}).get("result") or {}

    def evaluate(self, frame_id: str, expression: str, *,
                by_value: bool = True, timeout: Optional[float] = 30.0) -> Any:
        """An expression in the frame's utility world, made again in the
        frame's current world if the one it was aimed at has gone."""
        def attempt(deadline):
            return self._evaluate_in(
                self.context_id(frame_id, timeout=deadline.left()),
                expression, by_value=by_value, timeout=deadline.left())
        return self.in_current_world(attempt, timeout=timeout)

    def evaluate_in_utility(self, frame_id: str, expression: str, *,
                            by_value: bool = True,
                            timeout: Optional[float] = 30.0) -> Any:
        """Evaluate `expression` in the frame's isolated utility world."""
        return self.evaluate(frame_id, expression, by_value=by_value,
                             timeout=timeout)

    def _evaluate_in(self, context: str, expression: str, *, by_value: bool,
                     timeout: Optional[float]) -> Any:
        r = self._remote_in(context, expression, by_value=by_value, timeout=timeout)
        return r.get("value") if by_value else r.get("objectId")

    def _remote_in(self, context: str, expression: str, *, by_value: bool,
                   timeout: Optional[float]) -> dict:
        """The engine's whole RemoteObject for `expression` in `context`."""
        return self._result(self._send_in(
            "Runtime.evaluate",
            {"executionContextId": context,
             "expression": expression, "returnByValue": by_value},
            timeout=timeout))

    def call(self, frame_id: str, declaration: str, *arguments,
             by_value: bool = True, timeout: Optional[float] = 30.0,
             repeatable: bool = True) -> Any:
        """`declaration` is a JS declaration; the FIRST argument passed
        is always the InjectedScript, the way the driver does it.

        Made again in the frame's current world when the one it was aimed at
        has gone, unless an argument is an element's objectId: see
        `in_current_world`. The InjectedScript itself is not such an
        argument - each world has its own, and `handle()` gives the one of the
        world the call is sent to.

        ⛔ `repeatable=False` WHEN THE DECLARATION CARRIES THE CALLER'S CODE
        (`$$eval`): it is sent once, and a world that went under it is
        `ContextDestroyed`. Only the caller knows which kind of declaration it
        passes; this package's own reads are the default. [B285]"""
        values = [a if isinstance(a, dict) and ("objectId" in a or "value" in a)
                  else {"value": a} for a in arguments]

        def attempt(deadline):
            script = self.handle(frame_id)
            # The context the script was built in, not one read again: the
            # objectId means something only there.
            context = self._handle[frame_id][0]
            return self._result(self._send_in(
                "Runtime.callFunction",
                {"executionContextId": context,
                 "functionDeclaration": declaration,
                 "args": [{"objectId": script}] + values,
                 "returnByValue": by_value},
                timeout=deadline.left()))

        if not repeatable or any("objectId" in a for a in values):
            r = attempt(Deadline(timeout))
        else:
            r = self.in_current_world(attempt, timeout=timeout)
        return r.get("value") if by_value else r.get("objectId")

    def handle(self, frame_id: str) -> str:
        """The frame's InjectedScript, built once per world it lives in.

        ⛔ "Built only once" was the old sentence and it was the bug. Once per
        FRAME is wrong: the script is an object inside one execution context,
        and the frame outlives its contexts - every navigation replaces them,
        and so does a restore from the back forward cache. What this returns
        has to be the script of the world the frame has NOW.

        Asking `contexts` is the whole of the check, and it is decidable at any
        moment from state this client already keeps. The alternative, which is
        what stood here, was to keep the objectId and trust that some earlier
        event had removed it when it went stale; a restore is exactly where
        that trust is misplaced.
        """
        current = self.contexts.get((frame_id, UTILITY_WORLD))
        cached = self._handle.get(frame_id)
        if cached is not None and current is not None and cached[0] == current:
            return cached[1]
        options = {
            # ⛔ `isUnderTest` FALSE, always. If true, the InjectedScript
            # plants `window.builtins` and `window.__injectedScript` on
            # the page's window, ENUMERABLE: it is the tell that
            # `31-client-fork.md` §3.3 declares turned off, and turning
            # it back on from here would restore it.
            "isUnderTest": False,
            "sdkLanguage": "python",
            "testIdAttributeName": "data-testid",
            "stableRafCount": 1,
            "browserName": "firefox",
            "shouldPrependErrorPrefix": False,
            # ⛔ TRUE, and this is the line that keeps the 13 listeners
            # out: with false the constructor installs them on the
            # PAGE's addEventListener.
            "isUtilityWorld": True,
            "customEngines": [],
        }
        source = _SOURCE.read_text(encoding="utf-8")
        expression = ("(() => { const module = {};\n%s\n"
                      "return new (module.exports.InjectedScript())"
                      "(globalThis, %s); })();"
                      % (source, json.dumps(options)))
        # ⛔ THE CONTEXT IT IS STORED WITH IS THE ONE IT WAS BUILT IN. Until
        # 41.36.0 the context was read again after the build, and a frame that
        # navigated in between paired the objectId with a world it did not
        # exist in. Pairing it with the context the build was sent to is exact;
        # if that context is gone, the build raises `ContextDestroyed` and the
        # caller's `in_current_world` asks again.
        context = self.context_id(frame_id)
        oid = self._evaluate_in(context, expression, by_value=False,
                                timeout=None)
        if not oid:
            raise EvaluationError(
                "the InjectedScript did not return an object: "
                "is the source the right one?")
        self._handle[frame_id] = (context, oid)
        return oid

    # ── the little needed on top ────────────────────────────────────────────
    def query_selector(self, frame_id: str, selector: str,
                       *, strict: bool = False) -> Optional[str]:
        """The objectId of the first matching element, or None."""
        return self.call(
            frame_id,
            "(injected, sel, strict) => {"
            "  const p = injected.parseSelector(sel);"
            "  return injected.querySelector(p, document, strict) || null; }",
            selector, strict, by_value=False)

    def count(self, frame_id: str, selector: str) -> int:
        return self.call(
            frame_id,
            "(injected, sel) => injected.querySelectorAll("
            "injected.parseSelector(sel), document).length",
            selector)

    def evaluate_in_caller(self, frame_id: str, expression: str, *,
                           by_value: bool = True, timeout: Optional[float] = 30.0,
                           repeatable: bool = False):
        """Evaluate the CALLER's code, in the caller's world [B322].

        ⛔ THE CALLER'S CODE NEVER RUNS IN THE UTILITY WORLD. Two reasons. The
        caller expects the page's own additions (`window.__APP_STATE__`, a
        node's expandos, the page's functions), which the utility world's Xray
        hides. And `set_content` needs it: the utility world has an EXTENDED
        principal (deliberately, so closed shadow roots are reachable), and
        Gecko requires `document.open()` to run under a principal EQUAL to the
        document's; from the utility world it answers `The operation is
        insecure` every time (measured on 2026-08-27). The caller's world has
        the page's principal, so both hold, and its hybrid Xrays keep the
        page's replacements of standard APIs out of the caller's way.

        ⛔ SENT ONCE BY DEFAULT. What runs here is the caller's code
        (`page.evaluate`, `evaluate_handle`, `set_content`, a script tag): a
        world that went under it is `ContextDestroyed`, as Playwright raises
        "Execution context was destroyed, most likely because of a navigation".
        From 41.36.0 to 41.37.0 it was made again in the new world, and a script
        waiting on a promise when its page navigated ran twice ([B285]).
        `repeatable=True` is for a library's fixed read that has no effect (the
        MCP's snapshot), which the caller declares: made again in the frame's
        current world, as `call` makes this package's own reads.
        """
        def attempt(deadline):
            return self._evaluate_in(
                self.caller_context(frame_id, timeout=deadline.left()),
                expression, by_value=by_value, timeout=deadline.left())
        if repeatable:
            return self.in_current_world(attempt, timeout=timeout)
        return attempt(Deadline(timeout))

    def evaluate_in_caller_remote(self, frame_id: str, expression: str, *,
                                  timeout: Optional[float] = 30.0) -> dict:
        """The caller's expression in the caller's world, answered as the
        engine's WHOLE RemoteObject (`objectId`, `type`, `subtype`, or a value).

        What a client needs to turn the result into a handle of the right kind
        [B324]: a node (`subtype` 'node') is adopted into the utility world,
        where every element read and action of this package runs, and any other
        object stays in the caller's world, where its own reads have to run. An
        objectId alone, which `evaluate_in_caller(by_value=False)` returns,
        cannot tell the two apart. Sent once, as `evaluate_in_caller` ([B285])."""
        deadline = Deadline(timeout)
        return self._remote_in(self.caller_context(frame_id, timeout=deadline.left()),
                               expression, by_value=False, timeout=deadline.left())

    def poll_in_caller(self, frame_id: str, expression: str, *,
                       timeout: Optional[float] = 30.0) -> Optional[dict]:
        """One turn of a wait on the caller's predicate in its world: the
        engine's RemoteObject when the value is truthy as JavaScript judges it
        (`js_truthy`), None when it is not: a turn of `wait_for_function`.
        pyppeteer's `waitForFunction` sends a function with its arguments
        through its own call, and judges what comes back with the same
        `js_truthy`, so the two waits cannot disagree on what truthy is.

        The caller's code runs once per turn, by reference, so a truthy value
        is already the handle the wait returns and nothing runs it a second
        time to get one. A falsy OBJECT (only `document.all` is) is released
        here, in the context it lives in, so a turn leaves nothing behind.
        Sent once, as `evaluate_in_caller`: a world that went under it is
        `ContextDestroyed` ([B285])."""
        deadline = Deadline(timeout)
        context = self.caller_context(frame_id, timeout=deadline.left())
        remote = self._remote_in(context, expression, by_value=False,
                                 timeout=deadline.left())
        if js_truthy(remote):
            return remote
        if "objectId" in remote:
            self.release(context, remote["objectId"])
        return None

    def query_selector_all(self, frame_id: str, selector: str,
                           *, root: Optional[str] = None,
                           timeout: Optional[float] = 30.0) -> list:
        """Every match, as a list of objectIds the caller must dispose.

        ⛔ IT RETURNS HANDLES, AND EACH ONE HOLDS A DOM NODE ALIVE. A page with
        a thousand matches leaves a thousand nodes uncollectable until they are
        disposed, which is a leak that grows with the page and not with the
        code. The caller owns them; there is no scope here that could.
        """
        def attempt(deadline):
            script = self.handle(frame_id)
            context = self._handle[frame_id][0]
            if root is None:
                decl = ("(injected, sel) => injected.querySelectorAll("
                        "injected.parseSelector(sel), document)")
                args = [{"objectId": script}, {"value": selector}]
            else:
                decl = ("(injected, root, sel) => injected.querySelectorAll("
                        "injected.parseSelector(sel), root)")
                args = [{"objectId": script}, {"objectId": root},
                        {"value": selector}]
            found = self._result(self._send_in(
                "Runtime.callFunction",
                {"executionContextId": context,
                 "functionDeclaration": decl,
                 "args": args,
                 "returnByValue": False},
                timeout=deadline.left())).get("objectId")
            if not found:
                return []
            try:
                places = self.properties(context, found)
                indexed = sorted(
                    (int(place["name"]), place["value"].get("objectId"))
                    for place in places
                    if place["name"].isdigit()
                    and isinstance(place.get("value"), dict)
                )
                return [oid for _, oid in indexed if oid]
            finally:
                self.release(context, found)

        if root is not None:
            return attempt(Deadline(timeout))
        return self.in_current_world(attempt, timeout=timeout)

    def scroll_into_view(self, frame_id: str, element: str,
                         rect: Optional[dict] = None) -> None:
        """Bring the element into the viewport, or `rect` of it ({x, y,
        width, height} in the element's own box: a point is a rect of size 0).

        The engine's `Page.scrollIntoViewIfNeeded` (firefox-58): the page's
        own `scrollIntoView`, reached through the Xray so a site that replaced
        it changes nothing, only when the element or the rect is not in full
        view in its frame and every frame above, and centred, so a sticky
        header does not cover the point. A click on an element already in view
        moves nothing, as in a real browser. Until firefox-58 the command
        failed on every node and this was a script injected into the page;
        that script, and the dropped `rect`, are gone.
        """
        params = {"frameId": frame_id, "objectId": element}
        if rect is not None:
            params["rect"] = rect
        self.c.send("Page.scrollIntoViewIfNeeded", params,
                    session=self.session)
        ctx = self.contexts.get((frame_id, UTILITY_WORLD))
        if ctx is None:
            return
        try:
            self._result(self._send_in(
                "Runtime.callFunction",
                {"executionContextId": ctx,
                 "functionDeclaration": _SCROLL_CLIPPED_INTO_VIEW_JS,
                 "args": [{"objectId": element}, {"value": rect}],
                 "returnByValue": True},
                timeout=None))
        except (ContextDestroyed, EvaluationError, ProtocolError):
            pass

    def is_clipped_by_scroll_container(self, frame_id: str, element: str,
                                       rect: Optional[dict] = None) -> bool:
        """True when `element` (or `rect` inside it) is clipped by an ancestor
        with `overflow: auto/scroll/hidden/clip`, even if its window coordinates
        lie inside the main viewport."""
        ctx = self.contexts.get((frame_id, UTILITY_WORLD))
        if ctx is None:
            return False
        try:
            r = self._result(self._send_in(
                "Runtime.callFunction",
                {"executionContextId": ctx,
                 "functionDeclaration": _CLIPPED_BY_SCROLL_CONTAINER_JS,
                 "args": [{"objectId": element}, {"value": rect}],
                 "returnByValue": True},
                timeout=None))
            return bool(r.get("value"))
        except (ContextDestroyed, EvaluationError, ProtocolError):
            return False

    def frame_origin(self, frame_id: str) -> dict:
        """Where this frame's viewport starts, in the css pixels of the MAIN
        frame's viewport: `{"x": ..., "y": ...}`.

        ⛔ IT COMES FROM THE ENGINE, and from its boxes, not from the page.
        The hit point a caller has is in the MAIN frame's space, because that
        is what `Page.getContentQuads` answers and what `dispatchMouseEvent`
        wants. To check it inside a nested frame it has to be expressed in THAT
        frame's space, and the shift is where the frame starts.

        It used to be the difference of `window.mozInnerScreenX/Y` of the main
        frame and of the frame. That is only true inside one process. A frame
        in another process (Fission) has a widget of its own, at the origin of
        the window like the top's, so both read the same, the difference was
        zero and the child was asked about the main frame's coordinate: it
        answered `<html>`, for every click on an element of such a frame. The
        engine carries the origin up one `<iframe>` at a time, the way it
        carries the quads of a node, so the shift is right at any depth and
        across any number of processes.
        """
        return self.c.send("Page.getFrameOrigin", {"frameId": frame_id},
                           session=self.session, timeout=None)

    def check_hit_target(self, frame_id: str, element: str, point) -> str:
        """Does `point` still belong to `element`? `"done"`, or what is there.

        ⛔ A PURE READ, and it replaced an interceptor. The bundle used to
        install capture listeners on the page's window and validate each event
        as it ARRIVED, blocking the ones that landed elsewhere. That was the
        last thing this package put on the page, and the blocking was itself a
        tell: a real `mousedown` that disappears under `preventDefault` is not
        something an input stack produces.

        The caller runs this BEFORE the action and again AFTER, which turns a
        target that moved into a retry instead of into a blocked event.
        """
        return self.call(
            frame_id,
            "(injected, el, x, y) => injected.checkHitTarget(el, {x, y})",
            {"objectId": element}, float(point[0]), float(point[1]))

    def element_states(self, frame_id: str, element: str,
                       states: list) -> dict:
        """Asks the injected script whether the element is actionable.

        Returns `{"ok": True}` or `{"ok": False, "missing": "<state>"}`.
        The states are Playwright's: `visible`, `stable`, `enabled`,
        `editable`. ⛔ `stable` is ASYNCHRONOUS (it waits two frames), so
        the function is `async` and the value must be awaited: without
        `await` you would get a Promise and every element would come out
        actionable.
        """
        return self.call(
            frame_id,
            "async (injected, el, states) => {"
            "  const r = await injected.checkElementStates(el, states);"
            "  if (r === undefined) return { ok: true };"
            "  if (typeof r === 'string') return { ok: false, missing: r };"
            "  return { ok: false, missing: r.missingState }; }",
            {"objectId": element}, states)

    def read(self, frame_id: str, element: str, what: str, *args) -> Any:
        """One of `_READS` on an element handle."""
        self._check_read(what, args)
        value = self.call(frame_id, _READS[what], {"objectId": element}, *args)
        return self._state_answer(args, value) if what == "state" else value

    def read_match(self, frame_id: str, selector: str, what: str, *args,
                   strict: bool = False,
                   timeout: Optional[float] = 30.0) -> tuple:
        """One of `_READS` on the element `selector` matches NOW:
        `(True, value)`, or `(False, None)` when nothing matches.

        ⛔ FOUND AND READ IN ONE COMMAND, AND THAT IS THE POINT. Resolving to a
        handle and reading through it is two commands with a navigation able
        to fall between them, and then the handle belongs to a world that is
        gone: measured 2026-10-12, a read right after `goto` on a page that
        replaces itself failed that way 5 times in 5. One command carries only
        values, so a world that vanishes under it is not an error at all:
        `call` makes it again in the frame's current world. Waiting for the
        element to appear is the caller's loop, because only the caller knows
        whether it waits (`inner_text`) or answers now (`is_visible`).
        """
        self._check_read(what, args)
        r = self.call(
            frame_id,
            "(injected, sel, strict, ...args) => {"
            "  const el = injected.querySelector("
            "    injected.parseSelector(sel), document, strict);"
            "  if (!el) return { found: false };"
            "  return { found: true, value: (%s)(injected, el, ...args) }; }"
            % _READS[what],
            selector, bool(strict), *args, timeout=timeout)
        if not r or not r.get("found"):
            return False, None
        value = r.get("value")
        return True, (self._state_answer(args, value) if what == "state"
                      else value)

    def read_all(self, frame_id: str, selector: str, what: str, *args,
                 timeout: Optional[float] = 30.0) -> list:
        """One of `_READS` on every element `selector` matches NOW, in
        document order (`locator.all_inner_texts()`, `all_text_contents()`).

        ⛔ A READ OF THIS PACKAGE, NOT THE CALLER'S CODE, and that is why it
        exists. Playwright's client asks for these two through
        `evalOnSelectorAll` with a fixed function, the same door as the
        caller's `$$eval`, and since 41.38.0 that door sends what it carries
        once ([B285]). Found and read in one command of values, as
        `read_match`, it is made again in the frame's current world when the
        page moves on under it: the MCP's `read_text` reads this way right
        after a navigation, on pages that replace themselves ([B282]).
        """
        self._check_read(what, args)
        read_fn = (
            "(injected, el) => (el && el.nodeType === 1"
            " && el.namespaceURI === 'http://www.w3.org/1999/xhtml'"
            " ? (el.innerText || '') : '')"
            if what == "innerText" else _READS[what]
        )
        return self.call(
            frame_id,
            "(injected, sel, ...args) => injected.querySelectorAll("
            "  injected.parseSelector(sel), document)"
            "  .map(el => (%s)(injected, el, ...args))" % read_fn,
            selector, *args, timeout=timeout) or []

    def _check_read(self, what: str, args: tuple) -> None:
        """A state outside the ones `elementState` knows is refused before
        anything is sent: it would answer a value that means nothing."""
        if what == "state" and args[0] not in self.KNOWN_STATES:
            raise ValueError("unknown state: %r (the real ones are %s)"
                             % (args[0], ", ".join(self.KNOWN_STATES)))

    def text_content(self, frame_id: str, element: str) -> str:
        return self.read(frame_id, element, "textContent")

    # ── the "DOM read" group from item 6 (§6.5), on handles; the texts are
    #    `_READS` ──────────────────────────────────────────────────────────

    #: The states that `injected.elementState` actually knows, read from
    #: its code and not assumed. Asking for one outside this set
    #: silently returns a value that means nothing.
    KNOWN_STATES = ("visible", "hidden", "enabled", "disabled", "editable",
                    "checked", "unchecked", "indeterminate", "non-inert")

    def element_state(self, frame_id: str, element: str, state: str) -> bool:
        """`is_visible`, `is_enabled`, `is_checked` and their siblings."""
        return self.read(frame_id, element, "state", state)

    def _state_answer(self, args: tuple, r: Any) -> bool:
        """What `injected.elementState` answered, as a boolean."""
        state = args[0]
        # ⛔ `elementState` does NOT return a boolean: it returns
        # `{matches, received}`, and on a detached node `received` is
        # `error:notconnected`. Reading it as a boolean would give
        # `True` for a non-empty dict, i.e. ALWAYS.
        if isinstance(r, dict):
            if isinstance(r.get("received"), str) and \
                    r["received"].startswith("error:"):
                raise EvaluationError(
                    "elementState(%s): %s" % (state, r["received"]))
            return bool(r.get("matches"))
        return bool(r)

    def inner_text(self, frame_id: str, element: str) -> str:
        return self.read(frame_id, element, "innerText")

    def inner_html(self, frame_id: str, element: str) -> str:
        return self.read(frame_id, element, "innerHTML")

    def input_value(self, frame_id: str, element: str) -> str:
        return self.read(frame_id, element, "inputValue")

    def get_attribute(self, frame_id: str, element: str, name: str):
        return self.read(frame_id, element, "attribute", name)

    def title(self, frame_id: str) -> str:
        return self.evaluate(frame_id, "document.title")

    def content(self, frame_id: str, *, include_shadow: bool = False) -> str:
        """`page.content()`: document doctype plus root element outer HTML,
        optionally serializing open and closed shadow roots when
        `include_shadow=True`.

        With `include_shadow=False` (default, matching Playwright), returns
        `doctype + documentElement.outerHTML`.

        With `include_shadow=True`, recursively collects open and closed shadow
        roots from the utility world, serializes them with
        `Element.getHTML({serializableShadowRoots: true, shadowRoots: roots})`,
        and wraps the result in the root `<html ...></html>` shell so the root
        element and its attributes are preserved.
        """
        doctype_js = (
            "  const q = (s) => s.includes('\"') ? \"'\" + s + \"'\" : '\"' + s + '\"';"
            "  const dt = document.doctype;"
            "  const doctype = dt ? ('<!DOCTYPE ' + dt.name"
            "    + (dt.publicId ? ' PUBLIC ' + q(dt.publicId) : '')"
            "    + (!dt.publicId && dt.systemId ? ' SYSTEM' : '')"
            "    + (dt.systemId ? ' ' + q(dt.systemId) : '')"
            "    + '>') : '';"
            "  const el = document.documentElement;"
            "  if (!el) return doctype;"
        )
        if not include_shadow:
            return self.evaluate(
                frame_id,
                "(() => {" + doctype_js + "  return doctype + el.outerHTML; })()")
        return self.evaluate(
            frame_id,
            "(() => {" + doctype_js +
            "  const roots = [];"
            "  const walk = (root) => {"
            "    for (const node of root.querySelectorAll('*')) {"
            "      const sr = node.shadowRoot;"
            "      if (sr) { roots.push(sr); walk(sr); }"
            "    }"
            "  };"
            "  walk(document);"
            "  const inner = el.getHTML("
            "    {serializableShadowRoots: true, shadowRoots: roots});"
            "  const shell = el.cloneNode(false).outerHTML;"
            "  const i = shell.lastIndexOf('</');"
            "  return doctype + (i >= 0"
            "    ? shell.slice(0, i) + inner + shell.slice(i) : shell);"
            "})()")

    def bounding_box(self, frame_id: str, element: str):
        """`bounding_box`: x, y, width, height from the quads, or None.

        ⛔ Goes through `Page.getContentQuads` and NOT through the
        page's `getBoundingClientRect`: that getter belongs to the
        site, and reading it would be accountable.
        """
        quads = self.content_quads(frame_id, element)
        if not quads:
            return None
        points = [p for q in quads
                  for p in (q["p1"], q["p2"], q["p3"], q["p4"])]
        x1 = min(p["x"] for p in points)
        y1 = min(p["y"] for p in points)
        x2 = max(p["x"] for p in points)
        y2 = max(p["y"] for p in points)
        return {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1}

    def content_quads(self, frame_id: str, element: str, *,
                      box: Optional[str] = None,
                      timeout: Optional[float] = None) -> list:
        """Element quads in main-frame CSS pixels.

        `box=None` or `"border"` returns border-box quads (matching Playwright's
        `bounding_box()`). `box="padding"` returns padding-box quads (Playwright's
        reference box for `position={x, y}`): uses `Page.getContentQuads(...,
        box="padding")` on engines that support it (Chromium CDP bridge and S7
        Firefox) and falls back cleanly on sealed r2 Firefox via Xray-safe
        utility-world `getBoxQuads({box: 'padding'})` / `(clientLeft, clientTop)`.
        """
        if not box or box == "border":
            r = self.c.send("Page.getContentQuads",
                            {"frameId": frame_id, "objectId": element},
                            session=self.session, timeout=timeout) or {}
            return list(r.get("quads") or [])

        if self._quads_box_supported is not False:
            try:
                r = self.c.send(
                    "Page.getContentQuads",
                    {"frameId": frame_id, "objectId": element, "box": box},
                    session=self.session,
                    timeout=timeout,
                ) or {}
                self._quads_box_supported = True
                return list(r.get("quads") or [])
            except ProtocolError as exc:
                msg = str(exc)
                if "box" in msg or "scheme" in msg:
                    self._quads_box_supported = False
                else:
                    raise

        quads = self.content_quads(frame_id, element, timeout=timeout)
        if not quads or box != "padding":
            return quads
        ctx = self.contexts.get((frame_id, UTILITY_WORLD))
        if ctx is None:
            return quads
        try:
            d = self._result(self._send_in(
                "Runtime.callFunction",
                {"executionContextId": ctx,
                 "functionDeclaration": _PADDING_QUAD_DELTA_JS,
                 "args": [{"objectId": element}],
                 "returnByValue": True},
                timeout=timeout)).get("value")
        except (ContextDestroyed, EvaluationError, ProtocolError):
            return quads
        if not isinstance(d, dict):
            return quads
        deltas = (
            (float(d.get("dp1x") or 0.0), float(d.get("dp1y") or 0.0)),
            (float(d.get("dp2x") or 0.0), float(d.get("dp2y") or 0.0)),
            (float(d.get("dp3x") or 0.0), float(d.get("dp3y") or 0.0)),
            (float(d.get("dp4x") or 0.0), float(d.get("dp4y") or 0.0)),
        )
        if all(dx == 0.0 and dy == 0.0 for dx, dy in deltas):
            return quads
        ex_x, ex_y, ey_x, ey_y = 1.0, 0.0, 0.0, 1.0
        try:
            origin = self.frame_origin(frame_id) or {}
            ex = origin.get("ex") or {}
            ey = origin.get("ey") or {}
            if ex and ey:
                ex_x = float(ex.get("x", 1.0))
                ex_y = float(ex.get("y", 0.0))
                ey_x = float(ey.get("x", 0.0))
                ey_y = float(ey.get("y", 1.0))
        except (ProtocolError, ReplyTimeout):
            pass
        q0 = quads[0]
        shifted = {}
        for key, (dx, dy) in zip(("p1", "p2", "p3", "p4"), deltas):
            pt = q0[key]
            shifted[key] = {
                "x": float(pt["x"]) + dx * ex_x + dy * ey_x,
                "y": float(pt["y"]) + dx * ex_y + dy * ey_y,
            }
        return [shifted, *quads[1:]]

    def padding_box_origin(self, frame_id: str, element: str, *,
                           timeout: Optional[float] = None):
        """Top-left `(x, y)` of `element`'s padding box in main-frame CSS pixels,
        or None when the element has no quad."""
        quads = self.content_quads(frame_id, element, box="padding", timeout=timeout)
        if not quads:
            return None
        q = quads[0]
        pts = (q["p1"], q["p2"], q["p3"], q["p4"])
        return (min(float(p["x"]) for p in pts),
                min(float(p["y"]) for p in pts))

    def frame_of_context(self, context_id: str):
        """Which frame owns this execution context, or None.

        ⛔ The registry is keyed the other way round - (frame, world) to
        context - because that is the direction every other caller needs. This
        is the one caller that arrives holding a context id and nothing else:
        `Page.fileChooserOpened` names the context the input lives in and never
        names the frame, so without this inversion the element could only be
        assumed to be in the main frame, which is wrong the moment a form sits
        in an iframe.
        """
        for (frame_id, _world), value in list(self.contexts.items()):
            if value == context_id:
                return frame_id
        return None

    def json_value_in(self, frame_id: str, world: str, element: str):
        """The value of an objectId, asked in the world it belongs to.

        ⛔ An objectId is resolved inside the context it is given, so a handle
        born in the caller's world cannot be read from the utility one. This
        is the only reader that takes the world as an argument: 'caller' for a
        value the caller's code produced, anything else for the utility world.
        """
        key = (frame_id, CALLER_WORLD if world == "caller" else UTILITY_WORLD)
        context = self.contexts.get(key)
        if context is None:
            return None
        r = self._result(self._send_in(
            "Runtime.callFunction",
            {"executionContextId": context,
             "functionDeclaration": "(v) => v",
             "args": [{"objectId": element}],
             "returnByValue": True},
            timeout=None))
        return r.get("value")

    def adopt(self, frame_id: str, element: Optional[str] = None, *,
              into: Optional[str] = None):
        """Move an objectId from the page's own world into the utility world.

        ⛔ AN objectId IS NOT PORTABLE BETWEEN WORLDS. Every other method here
        talks to the utility world, so a handle that arrived from the MAIN
        world - which is where `Page.fileChooserOpened` hands the input element
        from - cannot simply be passed to them: Juggler resolves an objectId
        inside the context it is given and answers that it does not exist.
        `Page.adoptNode` is the crossing, and it is the same one Playwright's
        own Firefox backend makes for this event.

        With no `element` the engine adopts the frame's OWNER - the `<iframe>`
        that holds `frame_id` - and it has to land in the world of the frame
        that element lives in, the parent, which is what `into` names. That is
        `frame.frame_element()`, and upstream's Firefox backend asks for it the
        same way.
        """
        params = {"frameId": frame_id,
                  "executionContextId": self.context_id(into or frame_id)}
        if element is not None:
            params["objectId"] = element
        answer = self._send_in("Page.adoptNode", params, timeout=None) or {}
        return ((answer.get("remoteObject") or {}).get("objectId")) or None

    def dispose(self, frame_id: str, element: str) -> None:
        """A retained objectId keeps a page DOM node alive.

        ⛔ `Runtime.disposeObject` ALSO wants the `executionContextId`:
        an objectId alone identifies nothing, because the same number
        can exist in two contexts.
        """
        try:
            self.c.post("Runtime.disposeObject",
                        {"executionContextId": self.context_id(frame_id),
                         "objectId": element},
                        session=self.session)
        except Exception:
            pass

    # ── the caller's world, for execute_script and the like ─────────────────
    #
    # ⛔ Every method below serves the CALLER's code (Selenium's
    # `execute_script`, Puppeteer's `evaluate`), the reason
    # `evaluate_in_caller` exists. What they take care of is that nothing
    # ELSE runs there: the arguments go in as protocol values and adopted
    # nodes, and the result is read back from the privileged side with
    # `Runtime.getObjectProperties`, which walks the object through the
    # Debugger and never calls a getter the page defined. (They lived only in
    # invisible_selenium's and invisible_puppeteer's copies until this module
    # moved into the core.)

    def caller_context(self, frame_id: str, *, timeout: Optional[float] = 30.0) -> str:
        """The id of the caller's world for a frame [B322].

        ⛔ IT EXISTS ONLY BECAUSE `install()` DECLARED IT. Until firefox-49 the
        caller's code ran in the page's own context, the one with the empty
        name; nothing here asks for that one any more.
        """
        context = self._world(frame_id, CALLER_WORLD, Deadline(timeout))
        if context is None:
            raise TimeoutError(
                "the caller's world never appeared for frame %s - did "
                "you call install()? Worlds seen: %s"
                % (frame_id, sorted(n for f, n in self.contexts
                                    if f == frame_id)))
        return context

    def evaluate_raw(self, context_id: str, expression: str, *,
                     by_value: bool = False,
                     timeout: Optional[float] = 30.0) -> dict:
        """`Runtime.evaluate` in a given context, returning the raw
        RemoteObject, as `call_raw` does for a function. Through `_send_in`
        like every command aimed at a context, so a context that has gone is
        `ContextDestroyed` and not the engine's raw text."""
        return self._result(self._send_in(
            "Runtime.evaluate",
            {"executionContextId": context_id, "expression": expression,
             "returnByValue": by_value},
            timeout=timeout))

    def call_raw(self, context_id: str, declaration: str, args: list, *,
                 by_value: bool = False, timeout: Optional[float] = 30.0) -> dict:
        """`Runtime.callFunction` in a given context, returning the raw
        RemoteObject (`value`, or `objectId` plus `type`/`subtype`).

        ⛔ A returned promise is AWAITED by the engine (`_awaitPromise` in
        Juggler's Runtime.js), which is what W3C `execute_script` specifies.
        """
        return self._result(self._send_in(
            "Runtime.callFunction",
            {"executionContextId": context_id,
             "functionDeclaration": declaration, "args": args,
             "returnByValue": by_value},
            timeout=timeout))

    def properties(self, context_id: str, object_id: str) -> list:
        """The enumerable properties of an object, own and inherited, each as
        `{"name", "value": RemoteObject}`. Read through the Debugger: no getter
        of the page runs, and an accessor comes back without a value."""
        r = self._send_in("Runtime.getObjectProperties",
                          {"executionContextId": context_id,
                           "objectId": object_id},
                          timeout=None) or {}
        return list(r.get("properties") or [])

    def by_value(self, context_id: str, object_id: str):
        """An object's JSON value, serialized by the engine's own sandbox.

        ⛔ `(v) => v` runs in the context the object lives in, but the
        serialization does not: Juggler stringifies in a separate global, so
        the page's `toJSON` overrides on built-ins are not consulted."""
        r = self._result(self._send_in(
            "Runtime.callFunction",
            {"executionContextId": context_id,
             "functionDeclaration": "(v) => v",
             "args": [{"objectId": object_id}], "returnByValue": True},
            timeout=None))
        return r.get("value")

    def node_to_caller(self, frame_id: str, element: str) -> Optional[str]:
        """Carry a node from the utility world into the caller's world."""
        answer = self._send_in(
            "Page.adoptNode",
            {"frameId": frame_id,
             "executionContextId": self.caller_context(frame_id),
             "objectId": element},
            timeout=None) or {}
        return ((answer.get("remoteObject") or {}).get("objectId")) or None

    _ARRAY_CHUNK_SIZE = 4096

    def nodes_to_caller(self, frame_id: str, elements, *,
                        batch_size: int = 256) -> list:
        """Carry a sequence of nodes from the utility world into the caller's
        world, pipelining `Page.adoptNode` in bounded windows when the
        connection supports `send_async`."""
        items = list(elements)
        if not items:
            return []
        context = self.caller_context(frame_id)
        send_async = getattr(self.c, "send_async", None)
        if len(items) == 1 or not callable(send_async):
            out = []
            try:
                for element in items:
                    answer = self._send_in(
                        "Page.adoptNode",
                        {"frameId": frame_id,
                         "executionContextId": context,
                         "objectId": element},
                        timeout=None) or {}
                    out.append(
                        ((answer.get("remoteObject") or {}).get("objectId"))
                        or None)
            except BaseException:
                self.release_many(context, out)
                raise
            return out

        limit = max(1, int(batch_size))
        if not isinstance(self.c, Connection):
            limit = min(limit, 32)
        out = []
        try:
            for start in range(0, len(items), limit):
                chunk = items[start:start + limit]
                pending = []
                for element in chunk:
                    params = {"frameId": frame_id,
                              "executionContextId": context,
                              "objectId": element}
                    pending.append((params, send_async(
                        "Page.adoptNode", params, session=self.session)))
                first_error = None
                for params, reply in pending:
                    try:
                        answer = reply.wait(timeout=None)[0] or {}
                    except ProtocolError as exc:
                        if first_error is None:
                            try:
                                self._classify_protocol_error(
                                    "Page.adoptNode", params, exc)
                            except BaseException as classified:
                                first_error = classified
                        continue
                    except BaseException as exc:
                        if first_error is None:
                            first_error = exc
                        continue
                    out.append(
                        ((answer.get("remoteObject") or {}).get("objectId"))
                        or None)
                if first_error is not None:
                    raise first_error
        except BaseException:
            self.release_many(context, out)
            raise
        return out

    def adopt_array_to_caller(self, frame_id: str, elements, *,
                              batch_size: int = 256) -> Optional[str]:
        """Adopt a utility-world JS Array `objectId` or a sequence of
        utility-world node `objectId`s into `frame_id`'s caller world as ONE
        JS Array `objectId`. Individual adopted node handles are released once
        placed in the returned Array."""
        if isinstance(elements, str):
            util_ctx = self.context_id(frame_id)
            places = self.properties(util_ctx, elements)
            indexed = sorted(
                (int(place["name"]), place["value"].get("objectId"))
                for place in places
                if place["name"].isdigit()
                and isinstance(place.get("value"), dict)
            )
            node_ids = [oid for _, oid in indexed if oid]
            try:
                return self.adopt_array_to_caller(
                    frame_id, node_ids, batch_size=batch_size)
            finally:
                self.release_many(util_ctx, node_ids)

        node_ids = list(elements)
        context = self.caller_context(frame_id)
        if not node_ids:
            return self.call_raw(
                context, "() => []", [], by_value=False, timeout=None
            ).get("objectId")
        adopted = self.nodes_to_caller(
            frame_id, node_ids, batch_size=batch_size)
        if any(copy is None for copy in adopted):
            self.release_many(context, adopted)
            return None
        array_oid = None
        try:
            first_chunk = adopted[:self._ARRAY_CHUNK_SIZE]
            array_oid = self.call_raw(
                context, "(...a) => a",
                [{"objectId": oid} for oid in first_chunk],
                by_value=False, timeout=None
            ).get("objectId")
            for start in range(self._ARRAY_CHUNK_SIZE, len(adopted),
                               self._ARRAY_CHUNK_SIZE):
                chunk = adopted[start:start + self._ARRAY_CHUNK_SIZE]
                self.call_raw(
                    context, "(arr, ...a) => { arr.push(...a); }",
                    [{"objectId": array_oid}]
                    + [{"objectId": oid} for oid in chunk],
                    by_value=True, timeout=None)
            return array_oid
        except BaseException:
            if array_oid:
                self.release(context, array_oid)
            raise
        finally:
            self.release_many(context, adopted)

    def eval_on_selector_all_in_caller(
        self,
        frame_id: str,
        selector: str,
        fn_src: str,
        arg_value: Any = None,
        *,
        root_id: Optional[str] = None,
        by_value: bool = True,
        timeout: Optional[float] = 30.0,
    ) -> Any:
        """Query all matching elements in the utility world, adopt them as one
        Array in `frame_id`'s caller world, and invoke `fn_src(elements, arg)`
        once in the caller's world."""
        deadline = Deadline(timeout)
        ids = self.query_selector_all(
            frame_id, selector, root=root_id, timeout=deadline.left())
        context = self.caller_context(frame_id, timeout=deadline.left())
        array_oid = None
        try:
            array_oid = self.adopt_array_to_caller(frame_id, ids)
            if array_oid is None:
                raise EvaluationError("Element is not attached to the DOM")
            remote = self.call_raw(
                context,
                "(elements, arg) => (%s)(elements, arg)" % fn_src,
                [{"objectId": array_oid}, {"value": arg_value}],
                by_value=by_value,
                timeout=deadline.left(),
            )
            return remote.get("value") if by_value else remote
        finally:
            if array_oid:
                self.release(context, array_oid)
            self.dispose_many(frame_id, ids)

    def release(self, context_id: str, object_id: str) -> None:
        """`Runtime.disposeObject` in an explicit context. Never raises."""
        try:
            self.c.post("Runtime.disposeObject",
                        {"executionContextId": context_id,
                         "objectId": object_id},
                        session=self.session)
        except Exception:
            pass

    def release_many(self, context_id: str, object_ids) -> None:
        """`Runtime.disposeObject` for every non-empty id in an explicit
        context. Never raises."""
        for object_id in object_ids:
            if not object_id:
                continue
            try:
                self.c.post("Runtime.disposeObject",
                            {"executionContextId": context_id,
                             "objectId": object_id},
                            session=self.session)
            except Exception:
                pass

    def dispose_many(self, frame_id: str, elements) -> None:
        """Dispose many utility-world objectIds in `frame_id`, resolving the
        utility context once. Never raises."""
        items = [el for el in elements if el]
        if not items:
            return
        context = self.contexts.get((frame_id, UTILITY_WORLD))
        if context is None:
            try:
                context = self.context_id(frame_id)
            except Exception:
                return
        self.release_many(context, items)
