from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
PIP_WHEEL = "pip-26.2.2-py3-none-any.whl"
PIP_VERSION = "26.2.2"
PIP_SHA256 = "fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70"
CERTIFI_VERSION = "2026.10.23"
PINNED_BOOTSTRAPS = [
    ".github/workflows/ci.yml",
    ".github/workflows/windows-hooks.yml",
    "install.bat",
    "scripts/test-in-container.sh",
    "tracing/cursor/scripts/run-hook",
]


@pytest.mark.parametrize("relative_path", PINNED_BOOTSTRAPS)
def test_pip_bootstraps_share_the_authenticated_wheel(relative_path):
    bootstrap = (ROOT / relative_path).read_text()

    assert PIP_WHEEL in bootstrap or (
        f'PIP_VERSION="{PIP_VERSION}"' in bootstrap and "pip-${PIP_VERSION}-py3-none-any.whl" in bootstrap
    )
    assert PIP_SHA256 in bootstrap


@pytest.mark.parametrize("relative_path", [".github/workflows/ci.yml", "scripts/smoke-install.sh"])
def test_wheelhouses_fetch_the_pinned_certifi(relative_path):
    """A range here would drift to a newer certifi than the one CI pins."""
    assert f"certifi=={CERTIFI_VERSION}" in (ROOT / relative_path).read_text()
