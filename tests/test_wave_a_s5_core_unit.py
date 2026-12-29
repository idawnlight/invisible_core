"""Unit tests for Track 1 / Slice S5 changes in `invisible_core`.

Covers:
1. `Connection.fail_session_pending` immediate wake & selective session failure +
   `Actions` translation of late `"did not handle mouse event"` on detached sessions;
3. `Actions._retry` scrolling overflow-clipped elements inside viewport & after
   `WrongHitTarget` + `InjectedScript.scroll_into_view` utility-world fallback;
4. `InjectedScript.content_quads(box='padding')` / `padding_box_origin` (native
   `box='padding'` and sealed r2 closed-world fallback with frame transform) +
   `Actions._center_point` padding-box offsets;
5. `Actions.drag_and_drop` with `source_position`/`target_position` and
   `source_frame_id`/`target_frame_id` (both `trial=True` and real drag);
7. `cache_root()` unwritable `$HOME` fallback (while never overriding explicit
   `INVISIBLE_PLAYWRIGHT_CACHE_DIR` or `XDG_CACHE_HOME`), `SessionFiles` and
   `build_launch_env` unwritable/unset `$HOME` fallback preserving `XDG_DATA_DIRS`.
"""
from __future__ import annotations

import os
import pathlib
import stat
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional

import pytest

from invisible_core import _engine_env, download, environment
from invisible_core.juggler import SessionFiles
from invisible_core.juggler._behaviour import PageActs
from invisible_core.juggler.actions import Actions
from invisible_core.juggler.connection import (
    Connection,
    EventListeners,
    PendingReply,
    ProtocolError,
    TargetClosedError,
)
from invisible_core.juggler.injected import InjectedScript, UTILITY_WORLD
from invisible_core.launch import build_launch_env

pytestmark = pytest.mark.unit


# ── Item 1: Connection.fail_session_pending & Actions guard ───────────────────

def _bare_connection() -> Connection:
    """Minimal Connection without a subprocess for unit-testing pending reply queues."""
    conn = Connection.__new__(Connection)
    EventListeners.__init__(conn)
    conn._lock = threading.Lock()
    conn._pending = {}
    conn._closed = False
    conn._close_reason = None
    conn._process = None
    conn._proc_exit = None
    conn._end_waits = {}
    conn.delivered = 0
    return conn


def test_fail_session_pending_wakes_only_matching_session_immediately() -> None:
    conn = _bare_connection()
    pending_s1_a = PendingReply(conn, "Page.dispatchMouseEvent", 1, threading.Event(), [])
    pending_s1_b = PendingReply(conn, "Runtime.evaluate", 2, threading.Event(), [])
    pending_s2 = PendingReply(conn, "Page.dispatchMouseEvent", 3, threading.Event(), [])
    pending_root = PendingReply(conn, "Browser.closePage", 4, threading.Event(), [])

    with conn._lock:
        conn._pending[1] = (pending_s1_a._ready, pending_s1_a._box, "S1")
        conn._pending[2] = (pending_s1_b._ready, pending_s1_b._box, "S1")
        conn._pending[3] = (pending_s2._ready, pending_s2._box, "S2")
        conn._pending[4] = (pending_root._ready, pending_root._box, None)

    caught: List[BaseException] = []
    started = threading.Event()

    def waiter() -> None:
        started.set()
        try:
            pending_s1_a.wait(5.0)
        except BaseException as exc:  # noqa: BLE001
            caught.append(exc)

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    assert started.wait(2.0)

    t0 = time.monotonic()
    count = conn.fail_session_pending("S1")
    thread.join(timeout=2.0)
    elapsed = time.monotonic() - t0

    assert count == 2
    assert not thread.is_alive()
    assert elapsed < 0.5
    assert len(caught) == 1 and isinstance(caught[0], TargetClosedError)
    assert "closed" in str(caught[0]).lower()

    with pytest.raises(TargetClosedError):
        pending_s1_b.wait(1.0)

    # Other sessions and browser-level calls stay pending and resolve normally.
    with conn._lock:
        assert sorted(conn._pending) == [3, 4]
    pending_s2._box.append(({"result": {"ok": "s2"}}, 1))
    pending_s2._ready.set()
    pending_root._box.append(({"result": {"ok": "root"}}, 2))
    pending_root._ready.set()
    assert pending_s2.wait(1.0)[0] == {"ok": "s2"}
    assert pending_root.wait(1.0)[0] == {"ok": "root"}


def test_fail_session_pending_custom_exception_and_empty_session() -> None:
    conn = _bare_connection()
    assert conn.fail_session_pending("") == 0
    assert conn.fail_session_pending("missing") == 0

    pending = PendingReply(conn, "Page.dispatchMouseEvent", 9, threading.Event(), [])
    with conn._lock:
        conn._pending[9] = (pending._ready, pending._box, "S9")
    custom = TargetClosedError("Page crashed")
    assert conn.fail_session_pending("S9", custom) == 1
    with pytest.raises(TargetClosedError, match="Page crashed"):
        pending.wait(1.0)


def test_actions_translates_did_not_handle_mouse_event_on_detached_session() -> None:
    class _Conn:
        _closed = False

        def send(self, method: str, params: Any = None, **kw: Any) -> Dict[str, Any]:
            if method == "Page.dispatchMouseEvent":
                raise ProtocolError("Page.dispatchMouseEvent: the page did not handle mouse event 6 within 5 s")
            return {}

    class _Lifecycle:
        main_frame = "main"
        _detached = False
        _gone = False

    lc = _Lifecycle()
    actions = Actions(_Conn(), "S1", lc, object(), acts=PageActs(1))

    # While attached, ProtocolError propagates unchanged.
    with pytest.raises(ProtocolError, match="did not handle mouse event"):
        actions._mouse_event("mouseup", (10.0, 20.0))

    # Once detached, translates cleanly to TargetClosedError (both direct and via Stroke).
    lc._detached = True
    with pytest.raises(TargetClosedError, match="closed"):
        actions._mouse_event("mouseup", (10.0, 20.0))
    with pytest.raises(TargetClosedError, match="closed"):
        actions._click_at_point((10.0, 20.0))


# ── Item 3: Overflow scroll-container & WrongHitTarget scroll-into-view ──────

class _ScrollFake:
    def __init__(self, *, clipped_first: bool = False, fail_hit_first: bool = False) -> None:
        self.y = 100.0
        self.clipped = clipped_first
        self.fail_hit_first = fail_hit_first
        self.scrolled: List[Any] = []
        self.hit_calls = 0

    def send(self, method: str, params: Any = None, **kw: Any) -> Dict[str, Any]:
        if method == "Page.getContentQuads":
            return {
                "quads": [{
                    "p1": {"x": 100.0, "y": self.y},
                    "p2": {"x": 200.0, "y": self.y},
                    "p3": {"x": 200.0, "y": self.y + 40.0},
                    "p4": {"x": 100.0, "y": self.y + 40.0},
                }]
            }
        return {}

    def query_selector(self, f: str, sel: str, strict: bool = False) -> str:
        return "el-1"

    def element_states(self, f: str, el: str, states: list) -> Dict[str, Any]:
        return {"ok": True}

    def check_hit_target(self, f: str, el: str, point: tuple) -> str:
        self.hit_calls += 1
        if self.fail_hit_first and self.hit_calls == 1:
            return "obscured by sticky header"
        return "done"

    def is_clipped_by_scroll_container(self, f: str, el: str, rect: Any = None) -> bool:
        return self.clipped

    def scroll_into_view(self, f: str, el: str, rect: Any = None) -> None:
        self.scrolled.append((f, el, rect))
        self.clipped = False
        self.y = 220.0

    def evaluate(self, f: str, expr: str) -> Dict[str, int]:
        return {"w": 1280, "h": 720}

    def dispose(self, f: str, el: str) -> None:
        pass


def test_actions_retry_scrolls_when_clipped_by_scroll_container_in_viewport() -> None:
    fake = _ScrollFake(clipped_first=True)

    class _LC:
        main_frame = "main"

    actions = Actions(fake, "S1", _LC(), fake, acts=PageActs(1))
    actions.click("#in-panel", timeout=2.0, trial=True)
    assert len(fake.scrolled) == 1
    assert fake.scrolled[0][0] == "main"


def test_actions_retry_scrolls_after_wrong_hit_target() -> None:
    fake = _ScrollFake(clipped_first=False, fail_hit_first=True)

    class _LC:
        main_frame = "main"

    actions = Actions(fake, "S1", _LC(), fake, acts=PageActs(1))
    actions.click("#behind-header", timeout=2.0, trial=True)
    assert len(fake.scrolled) == 1
    assert fake.hit_calls == 2


def test_injected_scroll_into_view_calls_utility_fallback_only_when_context_exists() -> None:
    class _Engine(EventListeners):
        def __init__(self) -> None:
            super().__init__()
            self.sent: List[Any] = []

        def send(self, method: str, params: Any = None, session: Any = None, timeout: Any = None) -> Dict[str, Any]:
            self.sent.append((method, params))
            if method == "Runtime.callFunction":
                return {"result": {"value": True}}
            return {}

    engine = _Engine()
    inj = InjectedScript(engine, "S1")
    inj.contexts[("f1", UTILITY_WORLD)] = "ctx-u1"
    inj.scroll_into_view("f1", "el-1")
    methods = [m for m, _ in engine.sent]
    assert methods == ["Page.scrollIntoViewIfNeeded", "Runtime.callFunction"]
    assert "scrollIntoView" in engine.sent[1][1]["functionDeclaration"]


# ── Item 4: Padding-box content_quads / padding_box_origin / _center_point ───

def test_content_quads_supports_native_box_and_sealed_r2_fallback() -> None:
    class _NativeEngine(EventListeners):
        def __init__(self) -> None:
            super().__init__()
            self.calls: List[Dict[str, Any]] = []

        def send(self, method: str, params: Any = None, session: Any = None, timeout: Any = None) -> Dict[str, Any]:
            if method == "Page.getContentQuads":
                self.calls.append(dict(params or {}))
                if (params or {}).get("box") == "padding":
                    return {"quads": [{"p1": {"x": 70.0, "y": 120.0}, "p2": {"x": 200.0, "y": 120.0},
                                       "p3": {"x": 200.0, "y": 210.0}, "p4": {"x": 70.0, "y": 210.0}}]}
                return {"quads": [{"p1": {"x": 50.0, "y": 100.0}, "p2": {"x": 220.0, "y": 100.0},
                                   "p3": {"x": 220.0, "y": 230.0}, "p4": {"x": 50.0, "y": 230.0}}]}
            return {}

    native = _NativeEngine()
    inj_native = InjectedScript(native, "S1")
    assert inj_native.bounding_box("f1", "el-1") == {"x": 50.0, "y": 100.0, "width": 170.0, "height": 130.0}
    assert inj_native.padding_box_origin("f1", "el-1") == (70.0, 120.0)
    assert inj_native._quads_box_supported is True
    assert native.calls[0] == {"frameId": "f1", "objectId": "el-1"}
    assert native.calls[1] == {"frameId": "f1", "objectId": "el-1", "box": "padding"}

    # Sealed r2 engine: closed-world rejects `box`, falls back to utility-world
    # delta + frame basis transform, and caches `_quads_box_supported = False`.
    class _SealedR2Engine(EventListeners):
        def __init__(self) -> None:
            super().__init__()
            self.box_attempts = 0

        def send(self, method: str, params: Any = None, session: Any = None, timeout: Any = None) -> Dict[str, Any]:
            if method == "Page.getContentQuads":
                if "box" in (params or {}):
                    self.box_attempts += 1
                    raise ProtocolError(
                        'Page.getContentQuads: Found property "<root>.box" - "padding" which is not described in this scheme'
                    )
                return {"quads": [{"p1": {"x": 50.0, "y": 100.0}, "p2": {"x": 220.0, "y": 100.0},
                                   "p3": {"x": 220.0, "y": 230.0}, "p4": {"x": 50.0, "y": 230.0}}]}
            if method == "Runtime.callFunction":
                return {
                    "result": {
                        "value": {
                            "dp1x": 20.0, "dp1y": 20.0,
                            "dp2x": -20.0, "dp2y": 20.0,
                            "dp3x": -20.0, "dp3y": -20.0,
                            "dp4x": 20.0, "dp4y": -20.0,
                        }
                    }
                }
            if method == "Page.getFrameOrigin":
                return {"x": 0.0, "y": 0.0, "ex": {"x": 1.0, "y": 0.0}, "ey": {"x": 0.0, "y": 1.0}}
            return {}

    r2 = _SealedR2Engine()
    inj_r2 = InjectedScript(r2, "S1")
    inj_r2.contexts[("f1", UTILITY_WORLD)] = "ctx-r2"
    assert inj_r2.padding_box_origin("f1", "el-1") == (70.0, 120.0)
    assert inj_r2._quads_box_supported is False
    # Second call never retries `box`.
    assert inj_r2.padding_box_origin("f1", "el-1") == (70.0, 120.0)
    assert r2.box_attempts == 1


def test_actions_center_point_uses_padding_box_origin_for_position() -> None:
    class _Conn:
        def send(self, method: str, params: Any = None, **kw: Any) -> Dict[str, Any]:
            return {"quads": [{"p1": {"x": 50.0, "y": 100.0}, "p2": {"x": 220.0, "y": 100.0},
                               "p3": {"x": 220.0, "y": 230.0}, "p4": {"x": 50.0, "y": 230.0}}]}

    class _Inj:
        def padding_box_origin(self, f: str, el: str, *, timeout: Any = None):
            return (70.0, 120.0)

    class _LC:
        main_frame = "main"

    actions = Actions(_Conn(), "S1", _LC(), _Inj(), acts=PageActs(1))
    assert actions._center_point("main", "el-1", None) == (135.0, 165.0)
    assert actions._center_point("main", "el-1", {"x": 5, "y": 5}) == (75.0, 125.0)


# ── Item 5: Actions.drag_and_drop frames & positions ─────────────────────────

def test_drag_and_drop_forwards_source_and_target_frames_and_positions() -> None:
    class _Conn:
        def __init__(self) -> None:
            self.events: List[Any] = []

        def send(self, method: str, params: Any = None, **kw: Any) -> Dict[str, Any]:
            if method == "Page.dispatchMouseEvent":
                p = params or {}
                self.events.append((p.get("type"), p.get("x"), p.get("y"), p.get("buttons")))
            return {}

    class _LC:
        main_frame = "main"

    conn = _Conn()
    actions = Actions(conn, "S1", _LC(), object(), acts=PageActs(1))
    retry_calls: List[Dict[str, Any]] = []

    def fake_retry(selector: str, fn: Any, **kw: Any) -> Any:
        retry_calls.append({"selector": selector, "frame_id": kw.get("frame_id"), "position": kw.get("position"), "trial": kw.get("trial")})
        pt = (110.0, 210.0) if selector == "#src" else (330.0, 440.0)
        return fn(kw.get("frame_id"), "el", pt)

    actions._retry = fake_retry  # type: ignore[method-assign]
    actions._glide = lambda point, buttons=0: conn.events.append(("glide", point[0], point[1], buttons))  # type: ignore[method-assign]
    actions._settle_before_press = lambda: None  # type: ignore[method-assign]

    # Trial mode checks both frames & positions without dispatching mouse events.
    actions.drag_and_drop(
        "#src", "#dst",
        source_frame_id="child-a",
        target_frame_id="child-b",
        source_position={"x": 4, "y": 6},
        target_position={"x": 8, "y": 9},
        trial=True,
    )
    assert conn.events == []
    assert retry_calls == [
        {"selector": "#src", "frame_id": "child-a", "position": {"x": 4, "y": 6}, "trial": True},
        {"selector": "#dst", "frame_id": "child-b", "position": {"x": 8, "y": 9}, "trial": True},
    ]

    retry_calls.clear()
    landed = actions.drag_and_drop(
        "#src", "#dst",
        source_frame_id="child-a",
        target_frame_id="child-b",
        source_position={"x": 4, "y": 6},
        target_position={"x": 8, "y": 9},
    )
    assert landed == (330.0, 440.0)
    assert retry_calls == [
        {"selector": "#src", "frame_id": "child-a", "position": {"x": 4, "y": 6}, "trial": None},
        {"selector": "#dst", "frame_id": "child-b", "position": {"x": 8, "y": 9}, "trial": None},
    ]
    assert ("mousedown", 110.0, 210.0, 1) in conn.events
    assert ("mouseup", 330.0, 440.0, 0) in conn.events


# ── Item 7: Unwritable $HOME fallback (cache_root, SessionFiles, build_launch_env) ──

@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="requires non-root POSIX permissions")
def test_cache_root_falls_back_on_unwritable_home_but_respects_explicit_overrides(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ro_home = tmp_path / "ro_home"
    ro_home.mkdir()
    ro_home.chmod(0o555)
    ro_override = tmp_path / "ro_override"
    ro_override.mkdir()
    ro_override.chmod(0o555)
    isolated_tmp = tmp_path / "isolated_tmp"
    isolated_tmp.mkdir()
    try:
        monkeypatch.delenv(environment.CACHE_DIR, raising=False)
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(ro_home))
        monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(isolated_tmp))
        expected = isolated_tmp / f"invisible-playwright-{os.getuid()}"
        assert download.cache_root() == expected

        # Explicit INVISIBLE_PLAYWRIGHT_CACHE_DIR must NEVER silently fall back.
        monkeypatch.setenv(environment.CACHE_DIR, str(ro_override))
        assert download.cache_root() == ro_override

        # Explicit XDG_CACHE_HOME must NEVER silently fall back.
        monkeypatch.delenv(environment.CACHE_DIR, raising=False)
        monkeypatch.setenv("XDG_CACHE_HOME", str(ro_override))
        assert download.cache_root() == ro_override / "invisible-playwright"
    finally:
        ro_home.chmod(0o755)
        ro_override.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="requires non-root POSIX permissions")
def test_session_files_and_build_launch_env_unwritable_home_fallback(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ro_home = tmp_path / "ro_home"
    ro_home.mkdir()
    ro_home.chmod(0o555)
    writable_cache = tmp_path / "my_cache"
    writable_cache.mkdir()
    try:
        # 1. SessionFiles with read-only HOME creates 0o700 dirs under files.tmp and preserves XDG_DATA_DIRS.
        files = SessionFiles(env={
            "PATH": "/usr/bin",
            "HOME": str(ro_home),
            "XDG_DATA_DIRS": "/usr/local/share:/usr/share",
        })
        try:
            tmp_dir = pathlib.Path(files.tmp)
            home_p = pathlib.Path(files.env["HOME"])
            cache_p = pathlib.Path(files.env["XDG_CACHE_HOME"])
            data_p = pathlib.Path(files.env["XDG_DATA_HOME"])
            assert home_p == tmp_dir / "home" and home_p.is_dir()
            assert cache_p == tmp_dir / "xdg-cache" and cache_p.is_dir()
            assert data_p == tmp_dir / "xdg-data" and data_p.is_dir()
            for d in (home_p, cache_p, data_p):
                assert stat.S_IMODE(d.stat().st_mode) == 0o700
            assert files.env["XDG_DATA_DIRS"] == "/usr/local/share:/usr/share"
        finally:
            files.remove()
        assert not tmp_dir.exists()

        # 2. SessionFiles with unset HOME + writable XDG_CACHE_HOME keeps the writable XDG_CACHE_HOME.
        files2 = SessionFiles(env={"PATH": "/usr/bin", "XDG_CACHE_HOME": str(writable_cache)})
        try:
            assert pathlib.Path(files2.env["HOME"]).parent == pathlib.Path(files2.tmp)
            assert files2.env["XDG_CACHE_HOME"] == str(writable_cache)
            assert pathlib.Path(files2.env["XDG_DATA_HOME"]).parent == pathlib.Path(files2.tmp)
        finally:
            files2.remove()

        # 3. build_launch_env with read-only HOME creates writable 0o700 fallback, stays idempotent
        #    under _engine_env.compose, and SessionFiles re-homes into its per-session tmp.
        env = build_launch_env(
            {"intl.locale.requested": "en-US"},
            base_env={
                "PATH": "/usr/bin",
                "HOME": str(ro_home),
                "XDG_DATA_DIRS": "/usr/share",
            },
        )
        assert os.access(env["HOME"], os.W_OK | os.X_OK)
        assert os.access(env["XDG_CACHE_HOME"], os.W_OK | os.X_OK)
        assert os.access(env["XDG_DATA_HOME"], os.W_OK | os.X_OK)
        assert env["XDG_DATA_DIRS"] == "/usr/share"
        assert _engine_env.compose(env, "en-US") == env

        files3 = SessionFiles(env=env)
        try:
            assert files3.env["HOME"] == env["HOME"]
            assert files3.env["XDG_CACHE_HOME"] == env["XDG_CACHE_HOME"]
            assert files3.env["XDG_DATA_HOME"] == env["XDG_DATA_HOME"]
            assert files3.env["XDG_DATA_DIRS"] == "/usr/share"
        finally:
            files3.remove()
    finally:
        ro_home.chmod(0o755)
