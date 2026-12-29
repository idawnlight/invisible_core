"""Unit tests for Track 1 adversarial review fixes inside invisible_core.

Covers:
- P0-3: InjectedScript.clear_crashed() clears _crashed and wakes _world() waiters
- P1-3: Actions._position_to_border_rect converts padding-box position to border-box rect;
        _CLIPPED_BY_SCROLL_CONTAINER_JS / _SCROLL_CLIPPED_INTO_VIEW_JS handle
        position: fixed (with containing-block check) and centre-point check when rect=None
- P1-4: InjectedScript.evaluate_in_utility() evaluates in UTILITY_WORLD
- P1-6: cache_root() / _temp_cache_fallback() creates 0o700 dir and falls back to
        process-private mkdtemp when pre-existing path is a symlink, wrong mode, or non-dir
"""
from __future__ import annotations

import os
import pathlib
import stat
import sys
import threading
from typing import Any, Dict, List, Optional

import pytest

from invisible_core import download, environment
from invisible_core.juggler.actions import Actions
from invisible_core.juggler.connection import TargetClosedError
from invisible_core.juggler.injected import (
    CALLER_WORLD,
    UTILITY_WORLD,
    InjectedScript,
    _CLIPPED_BY_SCROLL_CONTAINER_JS,
    _SCROLL_CLIPPED_INTO_VIEW_JS,
)


class _FakeConn:
    def __init__(self) -> None:
        self.listeners: List[Any] = []
        self.sent: List[tuple[str, Dict[str, Any], Optional[str]]] = []
        self.next_eval_value: Any = 42

    def add_listener(self, fn: Any) -> None:
        self.listeners.append(fn)

    def remove_listener(self, fn: Any) -> None:
        if fn in self.listeners:
            self.listeners.remove(fn)

    def emit(self, method: str, params: Dict[str, Any], session: str = "S1") -> None:
        for fn in list(self.listeners):
            fn(method, params, session)

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
        timeout: Optional[float] = 30.0,
    ) -> Dict[str, Any]:
        self.sent.append((method, dict(params or {}), session))
        if method == "Runtime.evaluate":
            return {"result": {"type": "number", "value": self.next_eval_value}}
        return {}

    def post(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        session: Optional[str] = None,
    ) -> None:
        self.sent.append((method, dict(params or {}), session))


def test_p0_3_injected_clear_crashed_allows_evaluate_after_commit_recovery() -> None:
    conn = _FakeConn()
    inj = InjectedScript(conn, "S1")
    try:
        conn.emit("Page.crashed", {})
        assert inj._crashed is True
        with pytest.raises(TargetClosedError, match="Page crashed"):
            inj.evaluate_in_caller("F1", "1 + 1", timeout=0.5)

        # Simulate goto(..., wait_until="commit") recovery clearing _crashed
        # BEFORE Runtime.executionContextCreated for the new document arrives.
        inj.clear_crashed()
        assert inj._crashed is False

        result_box: List[Any] = []
        err_box: List[BaseException] = []

        def _run_eval() -> None:
            try:
                result_box.append(inj.evaluate_in_caller("F1", "1 + 1", timeout=5.0))
            except BaseException as exc:
                err_box.append(exc)

        t = threading.Thread(target=_run_eval, daemon=True)
        t.start()

        # Deliver the recovered document's caller context shortly afterwards.
        conn.emit(
            "Runtime.executionContextCreated",
            {
                "executionContextId": "ctx-recovered",
                "auxData": {"frameId": "F1", "name": CALLER_WORLD},
            },
        )
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert not err_box
        assert result_box == [42]
    finally:
        inj.detach()


def test_p1_4_injected_evaluate_in_utility_targets_utility_world() -> None:
    conn = _FakeConn()
    conn.next_eval_value = [{"name": "k", "value": "v"}]
    inj = InjectedScript(conn, "S1")
    try:
        conn.emit(
            "Runtime.executionContextCreated",
            {
                "executionContextId": "util-ctx-7",
                "auxData": {"frameId": "F1", "name": UTILITY_WORLD},
            },
        )
        out = inj.evaluate_in_utility("F1", "window.localStorage", timeout=5.0)
        assert out == [{"name": "k", "value": "v"}]
        eval_cmds = [p for m, p, _s in conn.sent if m == "Runtime.evaluate"]
        assert len(eval_cmds) == 1
        assert eval_cmds[0]["executionContextId"] == "util-ctx-7"
    finally:
        inj.detach()


def test_p1_3_actions_retry_converts_padding_position_to_border_box_rect() -> None:
    clipped_calls: List[Optional[Dict[str, Any]]] = []
    scroll_calls: List[Optional[Dict[str, Any]]] = []

    class _FakeInj:
        def query_selector(self, _f: str, _sel: str, strict: bool = False) -> str:
            return "OBJ-1"

        def element_states(self, _f: str, _el: str, _states: Any) -> Dict[str, Any]:
            return {"ok": True}

        def padding_box_origin(self, _f: str, _el: str, *, timeout: Optional[float] = None):
            # Border box at (40, 40) with 20px border -> padding box at (60, 60).
            return (60.0, 60.0)

        def content_quads(
            self,
            _f: str,
            _el: str,
            *,
            box: Optional[str] = None,
            timeout: Optional[float] = None,
        ) -> List[Dict[str, Dict[str, float]]]:
            if box == "padding":
                return [{
                    "p1": {"x": 60.0, "y": 60.0},
                    "p2": {"x": 190.0, "y": 60.0},
                    "p3": {"x": 190.0, "y": 150.0},
                    "p4": {"x": 60.0, "y": 150.0},
                }]
            return [{
                "p1": {"x": 40.0, "y": 40.0},
                "p2": {"x": 210.0, "y": 40.0},
                "p3": {"x": 210.0, "y": 170.0},
                "p4": {"x": 40.0, "y": 170.0},
            }]

        def is_clipped_by_scroll_container(
            self, _f: str, _el: str, rect: Optional[Dict[str, Any]] = None
        ) -> bool:
            clipped_calls.append(rect)
            return len(clipped_calls) == 1

        def scroll_into_view(
            self, _f: str, _el: str, rect: Optional[Dict[str, Any]] = None
        ) -> None:
            scroll_calls.append(rect)

        def evaluate(self, _f: str, _expr: str, **_kw: Any) -> Dict[str, int]:
            return {"w": 1280, "h": 720}

        def dispose(self, _f: str, _el: str) -> None:
            pass

    class _FakeLifecycle:
        main_frame = "F-MAIN"

    acts = Actions(_FakeConn(), "S1", _FakeLifecycle(), _FakeInj(), acts=None)
    got_points: List[Any] = []
    acts._retry(
        "#target",
        lambda _f, _el, pt: got_points.append(pt),
        position={"x": 5, "y": 5},
        timeout=5.0,
    )
    assert got_points == [(65.0, 65.0)]
    # Border=20 + padding position=(5, 5) => border-box rect offset=(25, 25).
    assert clipped_calls == [{"x": 25.0, "y": 25.0, "width": 0, "height": 0}]
    assert scroll_calls == [{"x": 25.0, "y": 25.0, "width": 0, "height": 0}]


def test_p1_3_scroll_clipping_js_handles_position_fixed_and_centre_point() -> None:
    for js in (_CLIPPED_BY_SCROLL_CONTAINER_JS, _SCROLL_CLIPPED_INTO_VIEW_JS):
        assert "position === 'fixed'" in js
        assert "st.transform" in js
        assert "st.filter" in js
        assert "st.perspective" in js
        assert "st.contain" in js
        assert "box.width / 2" in js
        assert "box.height / 2" in js


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="requires non-root POSIX permissions",
)
def test_p1_6_cache_root_temp_fallback_enforces_0o700_ownership_and_no_symlink(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ro_home = tmp_path / "ro_home"
    ro_home.mkdir()
    ro_home.chmod(0o555)
    uid = os.getuid()
    monkeypatch.delenv(environment.CACHE_DIR, raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(ro_home))
    try:
        # 1. Clean tmp dir -> created with exact 0o700 permissions.
        clean_tmp = tmp_path / "tmp_clean"
        clean_tmp.mkdir()
        monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(clean_tmp))
        got_clean = download.cache_root()
        assert got_clean == clean_tmp / f"invisible-playwright-{uid}"
        st = os.lstat(got_clean)
        assert stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
        assert st.st_uid == uid
        assert (st.st_mode & 0o777) == 0o700

        # 2. Pre-existing symlink -> rejected; falls back to private 0o700 mkdtemp.
        sym_tmp = tmp_path / "tmp_sym"
        sym_tmp.mkdir()
        decoy = tmp_path / "decoy_target"
        decoy.mkdir()
        (sym_tmp / f"invisible-playwright-{uid}").symlink_to(decoy)
        monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(sym_tmp))
        got_sym = download.cache_root()
        assert got_sym != sym_tmp / f"invisible-playwright-{uid}"
        assert got_sym.parent == sym_tmp
        st_sym = os.lstat(got_sym)
        assert stat.S_ISDIR(st_sym.st_mode) and not stat.S_ISLNK(st_sym.st_mode)
        assert st_sym.st_uid == uid
        assert (st_sym.st_mode & 0o077) == 0

        # 3. Pre-existing group/world-writable dir (0o755) -> rejected; falls back to private 0o700 mkdtemp.
        wide_tmp = tmp_path / "tmp_wide"
        wide_tmp.mkdir()
        bad_dir = wide_tmp / f"invisible-playwright-{uid}"
        bad_dir.mkdir(mode=0o755)
        bad_dir.chmod(0o755)
        monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(wide_tmp))
        got_wide = download.cache_root()
        assert got_wide != bad_dir
        assert got_wide.parent == wide_tmp
        st_wide = os.lstat(got_wide)
        assert stat.S_ISDIR(st_wide.st_mode) and not stat.S_ISLNK(st_wide.st_mode)
        assert st_wide.st_uid == uid
        assert (st_wide.st_mode & 0o077) == 0

        # 4. Pre-existing regular file -> rejected; falls back to private 0o700 mkdtemp.
        file_tmp = tmp_path / "tmp_file"
        file_tmp.mkdir()
        (file_tmp / f"invisible-playwright-{uid}").write_text("not a dir", encoding="utf-8")
        monkeypatch.setattr(download.tempfile, "gettempdir", lambda: str(file_tmp))
        got_file = download.cache_root()
        assert got_file != file_tmp / f"invisible-playwright-{uid}"
        assert got_file.parent == file_tmp
        st_file = os.lstat(got_file)
        assert stat.S_ISDIR(st_file.st_mode) and not stat.S_ISLNK(st_file.st_mode)
        assert (st_file.st_mode & 0o077) == 0
    finally:
        ro_home.chmod(0o755)
