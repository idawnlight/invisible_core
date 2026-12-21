# Invisible Core

This fork supplies the profile generator, Firefox preferences, shared Juggler
client, browser process management, and engine installer used by
[invisible_playwright](https://github.com/idawnlight/invisible_playwright).

The current pair is `invisible_core 162.89.0` and
`invisible_playwright 0.65.0`, using Firefox 162.0.1 from the native
[`firefox-162.0.1-r2` release](https://github.com/idawnlight/firefox_antidetect_patch/releases/tag/firefox-162.0.1-r2).
This release provides **Linux x86_64** binaries. Python 3.11 or newer and Git
are required.

Install both Python packages from their Git tags using uv:

```sh
uv venv .venv
. .venv/bin/activate
uv pip install \
  "invisible-core @ git+https://github.com/idawnlight/invisible_core.git@v162.89.0" \
  "invisible-playwright @ git+https://github.com/idawnlight/invisible_playwright.git@v0.65.0"
```

Start a session normally:

```python
from invisible_playwright import InvisiblePlaywright

with InvisiblePlaywright(seed=42, headless=True) as browser:
    page = browser.new_page()
    page.goto("https://example.com")
    print(page.title())
```

The first session downloads Firefox from the fork's GitHub Release. The
bundled seal selects the exact asset and records its SHA256, Firefox version,
BuildID, and source commit. The installer checks these values and reuses the
verified cache on later starts. Applications need no local Firefox build,
`binary_path`, or release-repository environment variable.

The [installation guide](https://github.com/idawnlight/invisible_playwright/blob/main/docs/installation.md)
includes Linux runtime dependencies and installation details. To download the
engine through the core alone:

```sh
python -c 'from invisible_core import ensure_binary; print(ensure_binary())'
```

Both Python repositories use `main` and their own version tags. The native
Firefox repository maintains `release/162`; its engine tags, such as
`firefox-162.0.1-r2`, are independent of the Python package versions. Updating
the default bundled seal requires a new core package version and the matching
wrapper dependency pin.

For development, install the two checkouts together with `uv pip install -e`.
The unit and integration suites are under `tests/`; release workflows build
and check the wheel and sdist before uploading them to GitHub Releases.

## License and independent maintenance

This repository is licensed under **MIT** (with the shared Juggler client files
retaining their Apache-2.0 licenses recorded in `THIRD_PARTY.md`). It was
forked from the MIT-licensed upstream releases through `v72.86.0` (prior to the
upstream PolyForm Noncommercial relicensing on 2026-12-08) and is independently
maintained via clean-room engineering under **MIT AND Apache-2.0**; no code
under non-commercial or source-available licenses is incorporated.
