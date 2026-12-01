"""scripts/mdm/macos/install.sh accepts the harnesses setup does, except copilot."""

import re

from core import install_table
from tests._pyproject import REPO_ROOT

INSTALL_SH = REPO_ROOT / "scripts" / "mdm" / "macos" / "install.sh"


def test_supported_harnesses_match_setup():
    match = re.search(r'^SUPPORTED_HARNESSES="([^"]*)"$', INSTALL_SH.read_text(), re.M)
    assert match, f"no SUPPORTED_HARNESSES in {INSTALL_SH}"
    expected = (set(install_table.INSTALLERS) - {"copilot"}) | set(install_table.ALIASES)
    assert set(match.group(1).split()) == expected
