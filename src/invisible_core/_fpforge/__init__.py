"""Internal Bayesian fingerprint generator used by invisible_playwright.

Private module - do not import from user code. Use
invisible_playwright.InvisiblePlaywright(seed=..., pin=...) instead.
"""
from .profile import (
    AudioProfile,
    CodecProfile,
    GPUProfile,
    HardwareProfile,
    Profile,
    ScreenProfile,
    WebGLProfile,
    WINDOWS_VERSIONS,
    generate_profile,
    usable_viewport_for_panel,
    validate_viewport_dict,
    validate_viewport_for_screen,
    validate_windows_version,
)

__all__ = [
    "generate_profile",
    "Profile",
    "GPUProfile",
    "ScreenProfile",
    "HardwareProfile",
    "AudioProfile",
    "CodecProfile",
    "WebGLProfile",
    "WINDOWS_VERSIONS",
    "usable_viewport_for_panel",
    "validate_viewport_dict",
    "validate_viewport_for_screen",
    "validate_windows_version",
]
