"""M4 browser executor source-level guarantees (no browser needed).

These lock the Chromium sandbox posture into the source so it cannot silently
regress: the sandbox is explicitly enabled and the forbidden flags never appear.
The real, runtime sandbox (userns + seccomp-BPF active) is proven by the Debian
12 host acceptance. Imported as source text because Playwright is only present
in the runner image, not the Coordinator test environment.
"""

from __future__ import annotations

from pathlib import Path

BROWSER_SRC = (Path(__file__).resolve().parent.parent / "runner" / "browser.py").read_text()


def test_chromium_sandbox_enabled_explicitly() -> None:
    assert '"chromium_sandbox": True' in BROWSER_SRC


def test_no_disable_sandbox_flags() -> None:
    # Check for the flags only as quoted string literals (actual launch args),
    # not as backticked prose in the module docstring.
    for flag in ("--no-sandbox", "--disable-seccomp-filter-sandbox"):
        assert f'"{flag}"' not in BROWSER_SRC
        assert f"'{flag}'" not in BROWSER_SRC
    assert "chromium_sandbox=False" not in BROWSER_SRC
    assert '"chromium_sandbox": False' not in BROWSER_SRC


def test_all_nine_action_types_present() -> None:
    for action in ("navigate", "click", "type", "select_option", "press_key",
                   "scroll", "wait_for", "extract", "download"):
        assert f'"{action}"' in BROWSER_SRC
