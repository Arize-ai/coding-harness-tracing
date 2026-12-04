""".gitignore keeps the runtime artifacts an install writes out of the repo."""

from __future__ import annotations

import os

import pytest

GITIGNORE = os.path.join(os.path.dirname(__file__), "..", "..", ".gitignore")


def _read_gitignore() -> str:
    with open(GITIGNORE) as f:
        return f.read()


# ---------------------------------------------------------------------------
# .gitignore updates
# ---------------------------------------------------------------------------


class TestGitignoreUpdates:
    """Verify .gitignore has the new runtime artifact entries."""

    @pytest.fixture(autouse=True)
    def _load(self):
        self.text = _read_gitignore()
        self.lines = self.text.splitlines()

    def test_has_runtime_artifacts_comment(self):
        assert "# Runtime artifacts (generated at install/run time, not versioned)" in self.text

    def test_has_state_dir(self):
        assert "state/" in self.lines

    def test_has_config_json(self):
        assert "config.json" in self.lines

    def test_has_logs_dir(self):
        assert "logs/" in self.lines

    def test_has_run_dir(self):
        assert "run/" in self.lines

    def test_ends_with_newline(self):
        assert self.text.endswith("\n"), ".gitignore must end with a newline"

    def test_entries_grouped_under_comment(self):
        """All four entries should follow the comment header."""
        comment_idx = None
        for i, line in enumerate(self.lines):
            if "Runtime artifacts" in line:
                comment_idx = i
                break
        assert comment_idx is not None
        remaining = self.lines[comment_idx + 1 :]
        # Filter out blank lines
        entries = [line for line in remaining if line.strip()]
        expected = {"state/", "config.json", "logs/", "run/"}
        assert expected.issubset(set(entries)), f"Expected entries {expected} under comment, got {entries}"

    def test_no_duplicate_entries(self):
        """Entries should not appear twice."""
        for entry in ["state/", "config.json", "logs/", "run/"]:
            count = self.lines.count(entry)
            assert count == 1, f"{entry} appears {count} times in .gitignore"
