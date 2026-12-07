"""The hidden desktop must admit the browser's own sandboxed processes.

At every GPU sandbox level of 1 or more Firefox's GPU process runs at Low integrity and inherits the desktop its parent is on
(sandboxBroker.cpp:1347-1348); the sandbox assumes that desktop admits a Low process (broker_services.cc:685-700). A desktop made
with a null security descriptor has no mandatory label, which Windows reads as Medium, and a Low process cannot create its
compositor window on it: retail 159.0 on such a desktop lost its GPU process 3 of 3 launches and read WebGL as null
(RetailCaptures run 46903007316). So the core creates the desktop with the DACL of the interactive desktop and a Low label, as
Chromium does for its alternate desktop, and writes no ``security.sandbox.*`` pref.

The test creates the desktop through the real ``_WindowsVirtualDesktop.start()`` and reads the label and the DACL back from the
created object. Windows only: a desktop and a mandatory label exist nowhere else.
"""
from __future__ import annotations

import sys

import pytest

from invisible_core._headless import _WindowsVirtualDesktop

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(sys.platform != "win32",
                       reason="a Win32 desktop and its mandatory label exist only on Windows"),
]

SE_WINDOW_OBJECT = 7
DACL_SECURITY_INFORMATION = 0x4
LABEL_SECURITY_INFORMATION = 0x10
SYSTEM_MANDATORY_LABEL_ACE_TYPE = 0x11
SECURITY_MANDATORY_LOW_RID = 0x1000
SECURITY_MANDATORY_MEDIUM_RID = 0x2000


class _Win:
    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes, self.wintypes = ctypes, wintypes
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        pv = ctypes.c_void_p
        self.kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        self.kernel32.LocalFree.argtypes = (pv,)
        self.kernel32.LocalFree.restype = pv
        self.user32.GetThreadDesktop.argtypes = (wintypes.DWORD,)
        self.user32.GetThreadDesktop.restype = wintypes.HANDLE
        self.advapi32.GetSecurityInfo.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, pv, pv,
            ctypes.POINTER(pv), ctypes.POINTER(pv), ctypes.POINTER(pv))
        self.advapi32.GetSecurityInfo.restype = wintypes.DWORD
        to_string = self.advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW
        to_string.argtypes = (pv, wintypes.DWORD, wintypes.DWORD,
                              ctypes.POINTER(ctypes.c_void_p), pv)
        to_string.restype = wintypes.BOOL

    def label_rid(self, handle):
        """The integrity RID of the object's mandatory label; Medium when it carries none (Windows' default)."""
        ct = self.ctypes
        sacl, sd = ct.c_void_p(), ct.c_void_p()
        err = self.advapi32.GetSecurityInfo(
            self.wintypes.HANDLE(handle), SE_WINDOW_OBJECT, LABEL_SECURITY_INFORMATION,
            None, None, None, ct.byref(sacl), ct.byref(sd))
        assert err == 0, "GetSecurityInfo(label) failed, WinError %d" % err
        try:
            if not sacl.value:
                return SECURITY_MANDATORY_MEDIUM_RID
            acl = ct.string_at(sacl.value, 8)
            ace_count = int.from_bytes(acl[4:6], "little")
            assert ace_count == 1, "the label ACL holds %d entries" % ace_count
            ace = ct.string_at(sacl.value + 8, 8)
            assert ace[0] == SYSTEM_MANDATORY_LABEL_ACE_TYPE, "the SACL entry is not a mandatory label"
            sid_at = sacl.value + 8 + 8
            sub_count = ct.string_at(sid_at + 1, 1)[0]
            sub_authorities = ct.string_at(sid_at + 8, 4 * sub_count)
            return int.from_bytes(sub_authorities[-4:], "little")
        finally:
            self.kernel32.LocalFree(sd)

    def dacl_sddl(self, handle):
        """The object's DACL as SDDL text, which spells every entry's SID and rights."""
        ct = self.ctypes
        sd = ct.c_void_p()
        err = self.advapi32.GetSecurityInfo(
            self.wintypes.HANDLE(handle), SE_WINDOW_OBJECT, DACL_SECURITY_INFORMATION,
            None, None, None, None, ct.byref(sd))
        assert err == 0, "GetSecurityInfo(DACL) failed, WinError %d" % err
        text = ct.c_void_p()
        try:
            assert self.advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                sd, 1, DACL_SECURITY_INFORMATION, ct.byref(text), None)
            try:
                return ct.wstring_at(text.value)
            finally:
                self.kernel32.LocalFree(text)
        finally:
            self.kernel32.LocalFree(sd)

    def interactive_desktop(self):
        return self.user32.GetThreadDesktop(self.kernel32.GetCurrentThreadId())


def test_the_hidden_desktop_is_labelled_low_and_carries_the_interactive_dacl():
    win = _Win()
    interactive = win.interactive_desktop()
    assert interactive, "this thread is on no desktop"
    vd = _WindowsVirtualDesktop()
    vd.start()
    try:
        rid = win.label_rid(vd._handle)
        assert rid == SECURITY_MANDATORY_LOW_RID, (
            "the hidden desktop's integrity label is 0x%x, not Low (0x1000): the browser's Low-integrity GPU process "
            "cannot create its window on it" % rid)
        assert win.dacl_sddl(vd._handle) == win.dacl_sddl(interactive), (
            "the hidden desktop does not carry the access list of the interactive desktop")
    finally:
        vd.stop()
    assert vd._handle is None
