#!/usr/bin/env python3
"""Shared library for coding-harness-tracing: state management, file locking, and span building.

Provides FileLock (cross-platform file locking), StateManager (per-session
key-value state backed by JSON files), and OTLP span building functions.
Replaces the jq-based state functions in common.sh lines 46-109 and
build_span/build_multi_span from common.sh lines 277-317 / codex common.sh lines 110-145.
"""

import atexit
import functools
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import IO, TYPE_CHECKING, Iterable, Literal, Optional, TextIO, TypedDict

import core
from core.otlp_proto import otlp_json_to_protobuf

if TYPE_CHECKING:
    from core.config import ReadState
    from core.extract import Findings

# ---------------------------------------------------------------------------
# Environment helper — reads tracing-related env vars with defaults
# ---------------------------------------------------------------------------


class _Env:
    """Lazy accessor for tracing-related environment variables.

    Property reads are live (not cached) so tests can monkeypatch os.environ.
    """

    def trace_enabled(self, harness: str) -> bool:
        """See resolve_trace()."""
        setting = resolve_trace(harness)
        if setting["source"] == "unreadable":
            error(f"Cannot read tracing settings for {harness}: {setting['path']}")
        return setting["enabled"]

    @property
    def project_name(self) -> str:
        return os.environ.get("ARIZE_PROJECT_NAME", "")

    def get_user_id(self, service_name: str = "") -> str:
        """Resolve user id, checking highest precedence first and returning on
        the first hit:

        1. ``ARIZE_USER_ID`` env var (env always wins; an explicit empty value
           blanks it)
        2. ``harnesses.<service_name>.user_id`` in the config file in effect (per-harness)
        3. top-level ``user_id`` in that file (global)
        → ``""`` if none set
        """
        raw = os.environ.get("ARIZE_USER_ID")
        if raw is not None:
            return raw
        cfg = self._top_level_config
        if service_name:
            harnesses = cfg.get("harnesses")
            if isinstance(harnesses, dict):
                entry = harnesses.get(service_name)
                if isinstance(entry, dict) and entry.get("user_id"):
                    return str(entry["user_id"])
        val = cfg.get("user_id")
        return str(val) if val else ""

    @property
    def user_id(self) -> str:
        return self.get_user_id()

    def _resolve_target(self, harness_cfg: dict) -> str:
        """Resolve the backend target: env-derived wins over the config target.

        ``PHOENIX_ENDPOINT`` → phoenix; ``ARIZE_API_KEY``+``ARIZE_SPACE_ID`` →
        arize; otherwise ``harness_cfg['target']`` (``""`` if unset). Mirrors the
        precedence in :func:`resolve_backend` so project-name resolution stays in
        sync with the backend actually chosen.
        """
        if self.phoenix_endpoint:
            return "phoenix"
        if self.api_key and self.space_id:
            return "arize"
        return harness_cfg.get("target", "") if isinstance(harness_cfg, dict) else ""

    def project_name_for(self, service_name: str = "") -> str:
        """Resolve a harness's project name from env + config.json, target-aware.

        Determines the backend target (env-derived, else the config entry) and
        returns the framework-scoped env override (``PHOENIX_PROJECT`` /
        ``PHOENIX_PROJECT_NAME`` on Phoenix, ``ARIZE_PROJECT_NAME`` on Arize),
        else the config ``project_name``, else ``""``. Adapters supply their own
        fallback (service name or cwd basename) when this returns empty.
        """
        harness_cfg = harness_settings(self._top_level_config, service_name)
        target = self._resolve_target(harness_cfg)
        return resolve_project_name(target, harness_cfg)

    @property
    def verbose(self) -> bool:
        return os.environ.get("ARIZE_VERBOSE", "").lower() == "true"

    @property
    def dry_run(self) -> bool:
        return os.environ.get("ARIZE_DRY_RUN", "false").lower() == "true"

    @property
    def log_file(self) -> str:
        # Each harness adapter sets ARIZE_LOG_FILE to its per-harness path under
        # ~/.arize/harness/logs/ at import time; the env var also acts as the
        # explicit user override. Fall back to the shared kit log only when no
        # adapter has run (e.g. ad-hoc imports of core.common).
        override = os.environ.get("ARIZE_LOG_FILE")
        if override:
            return override
        from core.constants import LOG_DIR

        return str(LOG_DIR / "agent-kit.log")

    @property
    def phoenix_endpoint(self) -> str:
        return os.environ.get("PHOENIX_ENDPOINT", "")

    @property
    def phoenix_project_name(self) -> str:
        # Phoenix-native project override, consulted only on the Phoenix backend.
        # PHOENIX_PROJECT is the var users reach for; PHOENIX_PROJECT_NAME mirrors
        # the Phoenix SDK's own env var. PHOENIX_PROJECT wins if both are set.
        return os.environ.get("PHOENIX_PROJECT", "") or os.environ.get("PHOENIX_PROJECT_NAME", "")

    @property
    def phoenix_api_key(self) -> str:
        # Phoenix auth token. Prefer the dedicated PHOENIX_API_KEY (written by the
        # installers and documented in the README); fall back to ARIZE_API_KEY for
        # backward compatibility with configs that reused the Arize key.
        return os.environ.get("PHOENIX_API_KEY", "") or os.environ.get("ARIZE_API_KEY", "")

    @property
    def api_key(self) -> str:
        return os.environ.get("ARIZE_API_KEY", "")

    @property
    def space_id(self) -> str:
        return os.environ.get("ARIZE_SPACE_ID", "")

    @functools.cached_property
    def _top_level_config(self) -> dict:
        """The config file in effect (system, else user), as a mapping. Loaded once per process."""
        try:
            from core.config import load_effective_config

            data = load_effective_config()
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @functools.cached_property
    def _logging_config(self) -> dict:
        """Top-level `logging` block from the config file in effect. Loaded once per process."""
        try:
            from core.config import load_effective_config

            block = load_effective_config().get("logging")
            return block if isinstance(block, dict) else {}
        except Exception:
            return {}

    # cached_property attributes that read config.json once per process. Kept in
    # one place so invalidate_caches() stays correct if a new cached read is added.
    _CACHED_CONFIG_PROPERTIES = ("_top_level_config", "_logging_config")

    def invalidate_caches(self) -> None:
        """Drop cached config reads so the next access reloads from disk.

        ``functools.cached_property`` stores its result in the instance
        ``__dict__``; popping the key forces recomputation. Used by tests (and
        any code that mutates config.json at runtime) to avoid serving stale
        config. Safe to call when nothing is cached.
        """
        for name in self._CACHED_CONFIG_PROPERTIES:
            self.__dict__.pop(name, None)

    def _resolve_log_flag(self, env_key: str, config_key: str, default: bool) -> bool:
        """env var > config.json `logging.<key>` > default."""
        raw = os.environ.get(env_key)
        if raw is not None:
            return raw.lower() == "true"
        val = self._logging_config.get(config_key)
        if isinstance(val, bool):
            return val
        return default

    @staticmethod
    def _parse_otel_resource_attributes() -> dict:
        """Parse OTEL_RESOURCE_ATTRIBUTES ("k1=v1,k2=v2") into a dict of str->str.

        Splits on ',', then on the first '=' per token. Trims whitespace from
        key and value. Tokens with no '=' or an empty key are skipped silently
        (fail-soft). Returns {} when the env var is unset or empty.
        """
        raw = os.environ.get("OTEL_RESOURCE_ATTRIBUTES", "")
        result: dict = {}
        if not raw:
            return result
        for token in raw.split(","):
            if "=" not in token:
                continue
            key, value = token.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not key:
                continue
            result[key] = value
        return result

    def custom_attributes(self, service_name: str = "") -> dict:
        """Resolve custom span attributes for a harness.

        Layered, later wins:
          1. top-level ``attributes:`` in config.json (global — all harnesses)
          2. ``harnesses.<service_name>.attributes:`` in config.json (per-harness)
          3. ``OTEL_RESOURCE_ATTRIBUTES`` env var (env always wins)

        Config values keep their JSON type (an int stays an int, bool stays
        bool); env values are always strings. Returns a fresh dict every call.
        """
        cfg = self._top_level_config
        merged: dict = {}

        glob = cfg.get("attributes")
        if isinstance(glob, dict):
            merged.update(glob)

        if service_name:
            harnesses = cfg.get("harnesses")
            if isinstance(harnesses, dict):
                entry = harnesses.get(service_name)
                if isinstance(entry, dict):
                    per = entry.get("attributes")
                    if isinstance(per, dict):
                        merged.update(per)

        merged.update(self._parse_otel_resource_attributes())

        return merged

    @property
    def log_prompts(self) -> bool:
        return self._resolve_log_flag("ARIZE_LOG_PROMPTS", "prompts", True)

    @property
    def log_tool_details(self) -> bool:
        return self._resolve_log_flag("ARIZE_LOG_TOOL_DETAILS", "tool_details", True)

    @property
    def log_tool_content(self) -> bool:
        return self._resolve_log_flag("ARIZE_LOG_TOOL_CONTENT", "tool_content", True)

    @property
    def log_skill_details(self) -> bool:
        return self._resolve_log_flag("ARIZE_LOG_SKILL_DETAILS", "skill_details", False)

    @property
    def log_skill_names(self) -> bool:
        return self._resolve_log_flag("ARIZE_LOG_SKILL_NAMES", "skill_names", False)

    @property
    def _extract_config(self) -> dict:
        block = self._top_level_config.get("extract")
        return block if isinstance(block, dict) else {}

    def _resolve_names(self, env_key: str, config_key: str, default: Iterable[str]) -> tuple[str, ...]:
        """env var (comma list) > config.json `extract.<key>` (list or comma string) > default; empty lists are skipped."""
        for raw in (os.environ.get(env_key), self._extract_config.get(config_key)):
            if isinstance(raw, str):
                raw = raw.split(",")
            if isinstance(raw, list):
                names = tuple(dict.fromkeys(n.strip() for n in raw if isinstance(n, str) and n.strip()))
                if names:
                    return names
        return tuple(default)

    @property
    def extract_enabled(self) -> bool:
        """``ARIZE_EXTRACT`` > config.json `extract.enabled` > False."""
        raw = os.environ.get("ARIZE_EXTRACT")
        if raw is not None:
            return raw.lower() == "true"
        val = self._extract_config.get("enabled")
        return val if isinstance(val, bool) else False

    @property
    def extractors(self) -> frozenset[str]:
        """Extractor names to run: ``ARIZE_EXTRACTORS`` > config.json `extract.extractors` > git and notion."""
        from core.extract import DEFAULT_EXTRACTORS

        return frozenset(n.lower() for n in self._resolve_names("ARIZE_EXTRACTORS", "extractors", DEFAULT_EXTRACTORS))

    @property
    def extract_sources(self) -> tuple[str, ...]:
        """Span attribute globs to scan: ``ARIZE_EXTRACT_SOURCES`` > config.json `extract.sources` > all."""
        return self._resolve_names("ARIZE_EXTRACT_SOURCES", "sources", ("*",))


env = _Env()


class TraceSetting(TypedDict):
    enabled: bool
    source: Literal["file", "env", "default", "unreadable"]
    path: str


def _claude_settings_file() -> Path:
    from tracing.claude_code.constants import SETTINGS_FILE

    return SETTINGS_FILE


def _codex_env_file() -> Path:
    from tracing.codex.constants import get_codex_home

    return get_codex_home() / "arize-env.sh"


def trace_settings_path(harness: str) -> Path:
    """settings/<harness>.json."""
    from core import constants

    return constants.SETTINGS_DIR / f"{harness}.json"


def harness_env(harness: str, migrate: bool = True) -> "tuple[Optional[dict], ReadState, Path]":
    """The ``env`` block of settings/<harness>.json, after migrating legacy env vars when *migrate*.

    Returns (block, state, path). Until settings/<harness>.json exists, Claude Code's settings.json
    and Codex's arize-env.sh are still read. A block that isn't an object of strings is unreadable.
    """
    from core.config import READ_MISSING, READ_OK, READ_UNREADABLE, json_field, read_json_file

    if migrate:
        migrate_legacy_env(harness)
        seed_trace_setting(harness)
    path = trace_settings_path(harness)
    data, state = read_json_file(path)
    if state == READ_MISSING:
        legacy, legacy_path = _legacy_env(harness)
        if legacy and legacy_path:
            return legacy, READ_OK, legacy_path
    if state == READ_OK:
        data, state = json_field(data, "env")
    if state != READ_OK:
        return None, state, path
    if not _is_env_block(data):
        return None, READ_UNREADABLE, path
    return data, READ_OK, path


def _is_env_block(data: object) -> bool:
    return isinstance(data, dict) and all(isinstance(v, str) for v in data.values())


def _legacy_env(harness: str) -> "tuple[dict, Optional[Path]]":
    try:
        if harness == "codex":
            return _legacy_codex_env(), _codex_env_file()
        if harness == "claude-code":
            return _legacy_claude_env()[0], _claude_settings_file()
    except (OSError, ValueError, RuntimeError):
        pass
    return {}, None


def apply_harness_env(harness: str) -> None:
    """Copy the ``env`` block of settings/<harness>.json into os.environ, overriding it."""
    block, _, _ = harness_env(harness)
    if block:
        os.environ.update(block)


def resolve_trace(harness: str, migrate: bool = True) -> TraceSetting:
    """settings/<harness>.json ``env.ARIZE_TRACE_ENABLED`` > ARIZE_TRACE_ENABLED env var > on.

    A settings file that exists but can't be read is off. Pass ``migrate=False`` to only read.
    """
    block, state, path = harness_env(harness, migrate=migrate)
    if block is not None and "ARIZE_TRACE_ENABLED" in block:
        return TraceSetting(enabled=block["ARIZE_TRACE_ENABLED"].lower() == "true", source="file", path=str(path))
    if state == "unreadable":
        return TraceSetting(enabled=False, source="unreadable", path=str(path))
    path = trace_settings_path(harness)
    raw = os.environ.get("ARIZE_TRACE_ENABLED")
    if raw is not None:
        return TraceSetting(enabled=raw.lower() == "true", source="env", path=str(path))
    return TraceSetting(enabled=True, source="default", path=str(path))


def update_harness_env(
    harness: str, values: Optional[dict] = None, defaults: Optional[dict] = None, remove: tuple = ()
) -> Path:
    """Write settings/<harness>.json: set *values*, add *defaults* only for missing keys, drop *remove*.

    Raises ValueError when the existing file can't be read, so a user's setting is never clobbered.
    """
    path = trace_settings_path(harness)
    with _trace_settings_lock(path):
        data = _load_trace_settings_for_update(harness, path)
        if harness == "claude-code":
            moved, settings = _legacy_claude_env()
            if moved and path.exists():
                _drop_legacy_claude_env(settings, moved)
        block = data.setdefault("env", {})
        block.update(values or {})
        for key in remove:
            block.pop(key, None)
        for key, value in (defaults or {}).items():
            block.setdefault(key, value)
        _write_trace_settings(path, data)
    return path


def _trace_settings_lock(path: Path) -> "FileLock":
    return FileLock(path.with_suffix(".lock"), break_on_timeout=False)


def _load_trace_settings_for_update(harness: str, path: Path) -> dict:
    from core.config import READ_MISSING, READ_OK, read_json_file

    # Carry over older Claude Code and Codex settings before the write makes
    # this file authoritative.
    migrate_legacy_env(harness)
    data, state = read_json_file(path)
    if state == READ_MISSING:
        legacy, _ = _legacy_env(harness)
        return {"env": legacy}
    if state != READ_OK or not isinstance(data, dict) or not _is_env_block(data.get("env", {})):
        raise ValueError(f"Cannot read {path}")
    return data


def _write_trace_settings(path: Path, data: dict) -> None:
    from core.config import holds_text

    text = json.dumps(data, indent=2) + "\n"
    if holds_text(path, text, encoding="utf-8"):
        _owner_only(path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temp_path, path)
    finally:
        Path(temp_path).unlink(missing_ok=True)


def set_harness_tracing(harness: str, enabled: bool) -> None:
    """Commit the configured value and the span export cutoff in one file replacement."""
    path = trace_settings_path(harness)
    with _trace_settings_lock(path):
        data = _load_trace_settings_for_update(harness, path)
        block = data.setdefault("env", {})
        # A missing key still has an effective value from the environment or
        # the enabled default. Compare against that value to detect a change.
        previous = block.get("ARIZE_TRACE_ENABLED", initial_trace_value()).lower() == "true"
        block["ARIZE_TRACE_ENABLED"] = "true" if enabled else "false"
        # An invalid cutoff makes every export fail, so replace it even when the
        # switch does not change. Otherwise this command reports success and
        # leaves tracing broken.
        if previous != enabled or not _is_export_boundary(data.get("trace_export_after_ns", 0)):
            # When tracing resumes, a hook can read old activity from a transcript.
            # This cutoff blocks spans that started before tracing resumed.
            data["trace_export_after_ns"] = time.time_ns()
        _write_trace_settings(path, data)


def _owner_only(path: Path) -> None:
    # The env block can hold API keys.
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def remove_harness_env(harness: str) -> None:
    """Clear managed tracing settings while preserving unrelated entries."""
    from core.config import READ_OK, read_json_file

    path = trace_settings_path(harness)
    with _trace_settings_lock(path):
        data, state = read_json_file(path)
        if state != READ_OK or not isinstance(data, dict) or not _is_env_block(data.get("env", {})):
            return

        block = data.get("env", {})
        managed_keys = ("ARIZE_TRACE_ENABLED", "ARIZE_USER_ID") if harness == "codex" else ("ARIZE_TRACE_ENABLED",)
        if not any(key in block for key in managed_keys) and "trace_export_after_ns" not in data:
            return

        for key in managed_keys:
            block.pop(key, None)
        if not block:
            data.pop("env", None)
        data.pop("trace_export_after_ns", None)
        if data:
            _write_trace_settings(path, data)
        else:
            path.unlink(missing_ok=True)


def _create_once(path: Path, text: str) -> bool:
    """Create *path* with *text*, atomically; never replaces an existing file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        _owner_only(tmp)
        # link() fails if the file appeared meanwhile, and readers never see a partial file.
        os.link(tmp, path)
        return True
    except OSError:
        return False
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _parse_env_lines(text: str) -> dict:
    """``KEY=VALUE`` / ``export KEY=VALUE`` lines, as arize-env.sh was always read (no shell expansion)."""
    found = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, sep, value = line.partition("=")
        if sep and key.strip():
            found[key.strip()] = value.strip().strip("\"'")
    return found


def _legacy_codex_env() -> dict:
    """Keys in arize-env.sh; empty when it's missing or unreadable."""
    try:
        return _parse_env_lines(_codex_env_file().read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return {}


def _legacy_claude_env() -> tuple[dict, dict]:
    """Arize keys in the ``env`` block of ~/.claude/settings.json, and the parsed file."""
    from core.config import read_json_file
    from tracing.claude_code.constants import ARIZE_ENV_KEYS

    data, _ = read_json_file(_claude_settings_file())
    block = data.get("env") if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return {}, {}
    moved = {k: v for k, v in block.items() if (k in ARIZE_ENV_KEYS or k.startswith("ARIZE_")) and isinstance(v, str)}
    return moved, data


def _drop_legacy_claude_env(data: dict, moved: dict) -> None:
    from core.config import write_text_if_changed

    block = data["env"]
    for key in moved:
        block.pop(key, None)
    if not block:
        del data["env"]
    write_text_if_changed(_claude_settings_file(), json.dumps(data, indent=2) + "\n")


def _drop_legacy_codex_env(path: Path, text: str) -> None:
    rest = [
        ln for ln in text.splitlines() if ln.strip() and not _parse_env_lines(ln) and not ln.strip().startswith("#")
    ]
    if rest:
        path.write_text("\n".join(rest) + "\n", encoding="utf-8")
    else:
        path.unlink()


LEGACY_ENV_HARNESSES = frozenset({"claude-code", "codex"})


def initial_trace_value() -> str:
    """ARIZE_TRACE_ENABLED from the environment, else ``"true"``."""
    return os.environ.get("ARIZE_TRACE_ENABLED", "true")


def seed_trace_setting(harness: str) -> bool:
    """Create a missing settings/<harness>.json with ARIZE_TRACE_ENABLED from initial_trace_value().

    Claude Code and Codex get theirs from migrate_legacy_env() instead. Returns whether it created
    the file; never raises.
    """
    if harness in LEGACY_ENV_HARNESSES:
        return False
    path = trace_settings_path(harness)
    if path.exists():
        return False
    return _create_once(path, json.dumps({"env": {"ARIZE_TRACE_ENABLED": initial_trace_value()}}, indent=2) + "\n")


def migrate_legacy_env(harness: str) -> bool:
    """Move Claude Code's or Codex's old Arize env vars into a new settings/<harness>.json.

    No-op when that file exists or there's nothing to move. Returns whether it migrated; never raises.
    """
    if harness not in LEGACY_ENV_HARNESSES:
        return False
    path = trace_settings_path(harness)
    try:
        if path.exists():
            return False
        if harness == "claude-code":
            moved, data = _legacy_claude_env()
        else:
            legacy = _codex_env_file()
            text = legacy.read_text(encoding="utf-8") if legacy.is_file() else ""
            moved = _parse_env_lines(text)
        if not moved or not _create_once(path, json.dumps({"env": moved}, indent=2) + "\n"):
            return False
        # settings.json is left for setup: Claude Code may be writing it during a session.
        if harness == "codex":
            _drop_legacy_codex_env(legacy, text)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def redact_content(allowed: bool, content: str) -> str:
    """Return content if logging is enabled, else a length-only placeholder.

    Used to keep size/debugging signal while stripping sensitive payloads
    (prompts, tool arguments, tool output) from exported spans.
    """
    text = content or ""
    if allowed:
        return text
    return f"<redacted ({len(text)} chars)>"


# harness -> (skill tool name, input key holding the skill name). Only harnesses
# whose skill calls were confirmed from real sessions; others keep tool flags.
_SKILL_TOOLS: dict[str, tuple[str, str]] = {
    "claude-code": ("Skill", "skill"),
    "opencode": ("skill", "name"),
    "gemini": ("activate_skill", "name"),
}


def is_skill_tool(harness: str, tool_name: Optional[str]) -> bool:
    """Return True if tool_name is this harness's skill tool, whatever its input."""
    entry = _SKILL_TOOLS.get(harness)
    return entry is not None and tool_name == entry[0]


def _parse_tool_input(tool_input: object) -> object:
    if isinstance(tool_input, str):
        try:
            return json.loads(tool_input)
        except ValueError:
            return None
    return tool_input


def skill_name_of(harness: str, tool_name: Optional[str], tool_input: object) -> Optional[str]:
    """Return the skill name if this tool call invokes a skill, else None. Accepts a dict or JSON string input."""
    if not is_skill_tool(harness, tool_name):
        return None
    parsed = _parse_tool_input(tool_input)
    if not isinstance(parsed, dict):
        return None
    name = parsed.get(_SKILL_TOOLS[harness][1])
    return name if isinstance(name, str) and name else None


def exported_skill_name(skill_name: Optional[str]) -> Optional[str]:
    """Return the skill.name value to send: the name, or a redaction marker when names are off."""
    if not skill_name:
        return None
    return redact_content(env.log_skill_names, skill_name)


def redact_skill_name(harness: str, tool_input: object) -> object:
    """Return tool_input with the skill-name value redacted, keeping its type (dict or JSON string)."""
    parsed = _parse_tool_input(tool_input)
    key = _SKILL_TOOLS[harness][1]
    if not isinstance(parsed, dict) or not isinstance(parsed.get(key), str):
        return tool_input
    redacted = {**parsed, key: redact_content(False, parsed[key])}
    return json.dumps(redacted) if isinstance(tool_input, str) else redacted


def scrub_skill_name(text: str, skill_name: Optional[str]) -> str:
    """Redact the skill name inside a short description string."""
    if not skill_name or not text:
        return text
    return text.replace(skill_name, redact_content(False, skill_name))


# ---------------------------------------------------------------------------
# ID and timestamp generation
# ---------------------------------------------------------------------------


def generate_trace_id() -> str:
    """Generate a 32-hex-char trace ID (replaces uuidgen | tr -d '-')."""
    return os.urandom(16).hex()


def generate_span_id() -> str:
    """Generate a 16-hex-char span ID (replaces uuidgen | tr -d '-' | cut -c1-16)."""
    return os.urandom(8).hex()


def get_timestamp_ms() -> int:
    """Current time in milliseconds since epoch (replaces date +%s%3N)."""
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def _is_verbose() -> bool:
    return os.environ.get("ARIZE_VERBOSE", "").lower() == "true"


def log(msg: str) -> None:
    """Verbose log — only written when ARIZE_VERBOSE=true. Goes to stderr."""
    if _is_verbose():
        print(f"[arize] {msg}", file=sys.stderr, flush=True)


def error(msg: str) -> None:
    """Error log — always written. Goes to stderr."""
    print(f"[arize:error] {msg}", file=sys.stderr, flush=True)


# Module-level handles for the active stderr redirect, read by
# restore_stderr_from_log_file(), original_stderr(), and flush_redirected_stderr().
_original_stderr: Optional[TextIO] = None
_redirected_log_fh: Optional[IO] = None


def redirect_stderr_to_log_file() -> None:
    """Tee ``sys.stderr`` to ``ARIZE_LOG_FILE`` (append, line-buffered).

    Each hook invocation is a separate process. Adapters should call this
    once at module import time so every entry point in the harness benefits
    without needing to wrap every function. With the redirect in place:

      - ``error(...)`` always writes → always lands in the log file.
      - ``log(...)`` writes only when ``ARIZE_VERBOSE=true`` → verbose
        noise lands in the file only when explicitly opted in.

    Idempotent: if a redirect is already active, this is a no-op. The original
    ``sys.stderr`` and the open file handle are stashed at module scope so
    ``restore_stderr_from_log_file()`` can reverse the redirect — useful in
    tests where adapter imports would otherwise leak stderr state across
    cases.

    Fail-soft: if the path can't be opened, stderr is left untouched and
    output falls back to whatever the host CLI does with hook stderr.
    No-op when ``ARIZE_LOG_FILE`` is unset.
    """
    global _original_stderr, _redirected_log_fh

    if _redirected_log_fh is not None:
        return  # already redirected

    log_file = os.environ.get("ARIZE_LOG_FILE")
    if not log_file:
        return
    try:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a", buffering=1, encoding="utf-8")
    except OSError:
        return

    _original_stderr = sys.stderr
    _redirected_log_fh = fh
    sys.stderr = fh
    # Restore on interpreter shutdown so atexit hooks (and any late prints)
    # don't write to an FD that's about to close.
    atexit.register(restore_stderr_from_log_file)


def original_stderr() -> TextIO:
    """The stream stderr would reach without the log redirect.

    While ``redirect_stderr_to_log_file()`` is active this is the stderr it
    replaced; otherwise it is ``sys.stderr``.
    """
    if _redirected_log_fh is not None and sys.stderr is _redirected_log_fh and _original_stderr is not None:
        return _original_stderr
    return sys.stderr


def flush_redirected_stderr() -> None:
    """Flush the stderr log redirect, if active, so another handle can append to the same file in order."""
    if _redirected_log_fh is None:
        return
    try:
        _redirected_log_fh.flush()
    except (OSError, ValueError):  # ValueError: already closed
        pass


def restore_stderr_from_log_file() -> None:
    """Reverse ``redirect_stderr_to_log_file()``. Idempotent.

    Restores the saved ``sys.stderr`` and closes the log file handle. Safe to
    call multiple times. No-op if no redirect is active.
    """
    global _original_stderr, _redirected_log_fh

    if _redirected_log_fh is None:
        return

    if _original_stderr is not None:
        sys.stderr = _original_stderr

    try:
        _redirected_log_fh.close()
    except OSError:
        pass

    _redirected_log_fh = None
    _original_stderr = None


def debug_dump(label: str, data: object) -> None:
    """Trace-level debug dump — only when ARIZE_TRACE_DEBUG=true.

    Writes JSON files to {STATE_DIR}/debug/{label}_{timestamp}.json.
    Used by Codex hooks for detailed payload inspection.
    """
    if os.environ.get("ARIZE_TRACE_DEBUG", "").lower() != "true":
        return
    try:
        from core.constants import STATE_BASE_DIR

        debug_dir = STATE_BASE_DIR / "debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        ts = int(time.time() * 1000)
        dump_file = debug_dir / f"{label}_{ts}.json"
        dump_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass  # debug dumps must never cause failures


# ---------------------------------------------------------------------------
# Target detection and span sending
# ---------------------------------------------------------------------------


def get_target() -> str:
    """Detect backend target from env vars.

    Returns "phoenix", "arize", or "none".
    """
    if env.phoenix_endpoint:
        return "phoenix"
    if env.api_key and env.space_id:
        return "arize"
    return "none"


# Top-level keys a harness entry inherits from the same file when it doesn't set them.
HARNESS_DEFAULT_KEYS = ("target", "endpoint", "api_key", "space_id", "project_name")


def harness_settings(cfg: dict, service_name: str) -> dict:
    """``harnesses.<service_name>`` over the file's top-level backend and project keys."""
    if not isinstance(cfg, dict):
        return {}
    merged = {k: cfg[k] for k in HARNESS_DEFAULT_KEYS if k in cfg}
    harnesses = cfg.get("harnesses")
    entry = harnesses.get(service_name) if isinstance(harnesses, dict) else None
    if isinstance(entry, dict):
        merged.update(entry)
    return merged


def resolve_project_name(target: str, harness_cfg: dict, fallback: str = "") -> str:
    """Resolve the project name for a resolved backend target.

    The env override is framework-scoped so a value configured for one backend
    never leaks into another: the Phoenix backend honors ``PHOENIX_PROJECT``
    then ``PHOENIX_PROJECT_NAME``; the Arize backend honors
    ``ARIZE_PROJECT_NAME``. When the target is unknown, either generic var is
    accepted for backward compatibility.

    This is why, on the Phoenix backend, the ``ARIZE_PROJECT_NAME`` the Claude
    Code installer historically baked into ``settings.json`` is ignored — see
    GitHub issue #74.

    Precedence: framework env var > ``harness_cfg['project_name']`` > fallback.
    """
    if target == "phoenix":
        env_override = env.phoenix_project_name
    elif target == "arize":
        env_override = env.project_name
    else:
        env_override = env.project_name or env.phoenix_project_name
    cfg_val = harness_cfg.get("project_name", "") if isinstance(harness_cfg, dict) else ""
    return env_override or cfg_val or fallback


def resolve_backend(span_dict: dict) -> dict:
    """Resolve backend config for a span payload.

    Precedence per field: env var > harnesses.<service_name> > top-level keys
    of the config file in effect (macOS system config, else
    ~/.arize/harness/config.json) > defaults. Used so marketplace-installed
    plugins (which skip the interactive wizard) can supply credentials
    purely via the runtime env block in ~/.claude/settings.json.

    Env vars consulted:
      - PHOENIX_ENDPOINT      → target=phoenix (overrides config target)
      - ARIZE_API_KEY         → target=arize when paired with ARIZE_SPACE_ID
      - ARIZE_SPACE_ID        → required for arize when env-only
      - ARIZE_PROJECT_NAME    → project_name override (Arize backend only)
      - PHOENIX_PROJECT /
        PHOENIX_PROJECT_NAME  → project_name override (Phoenix backend only)

    service_name is pulled from the span's resource attributes
    (resource.attributes[service.name]).

    Returns:
      {"target": "phoenix", "endpoint", "api_key", "project_name"} or
      {"target": "arize",   "endpoint", "api_key", "space_id", "project_name"}

    On any missing required field, logs a clear error via error() and
    returns {"target": "none", "project_name": project_name_or_""}.
    """
    _none = {"target": "none", "project_name": ""}

    service_name = _span_service_name(span_dict)
    if not service_name:
        error("No service.name attribute found on span — cannot resolve harness config.")
        return _none

    # Load config (may be empty or missing the harness entry)
    try:
        from core.config import load_effective_config

        cfg = load_effective_config()
    except Exception as e:
        from core.config import SYSTEM_CONFIG_FILE, effective_config_path

        if effective_config_path() == str(SYSTEM_CONFIG_FILE):
            error(f"Cannot read managed tracing configuration: {e}")
            return _none
        cfg = {}

    harness_cfg = harness_settings(cfg, service_name)

    # Resolve target first: env-derived backend takes precedence over config target
    target = env._resolve_target(harness_cfg)

    # Resolve project_name (target-aware): framework env var > config > service_name.
    # Env override is framework-scoped so ARIZE_PROJECT_NAME can't shadow a Phoenix
    # project (and vice versa) — see resolve_project_name / issue #74.
    project_name = resolve_project_name(target, harness_cfg, service_name)

    if not target:
        error(
            f"No backend configured for harness '{service_name}': set "
            f"ARIZE_API_KEY+ARIZE_SPACE_ID (or PHOENIX_ENDPOINT) in env, "
            f"or add a 'harnesses.{service_name}' entry to ~/.arize/harness/config.json."
        )
        return {"target": "none", "project_name": project_name}

    if target == "phoenix":
        endpoint = env.phoenix_endpoint or harness_cfg.get("endpoint", "")
        if not endpoint:
            error(
                f"Incomplete phoenix config for harness '{service_name}': missing endpoint "
                f"(set PHOENIX_ENDPOINT in env or add 'endpoint' to config.json)."
            )
            return {"target": "none", "project_name": project_name}
        return {
            "target": "phoenix",
            "endpoint": endpoint,
            "api_key": env.phoenix_api_key or harness_cfg.get("api_key", ""),
            "project_name": project_name,
        }

    if target == "arize":
        endpoint = harness_cfg.get("endpoint", "") or "otlp.arize.com:443"
        api_key = env.api_key or harness_cfg.get("api_key", "")
        space_id = env.space_id or harness_cfg.get("space_id", "")

        missing = []
        if not api_key:
            missing.append("api_key (set ARIZE_API_KEY)")
        if not space_id:
            missing.append("space_id (set ARIZE_SPACE_ID)")
        if missing:
            error(
                f"Incomplete arize config for harness '{service_name}': missing "
                f"{', '.join(missing)} or add to config.json."
            )
            return {"target": "none", "project_name": project_name}
        return {
            "target": "arize",
            "endpoint": endpoint,
            "api_key": api_key,
            "space_id": space_id,
            "project_name": project_name,
        }

    error(f"Unknown target '{target}' for harness '{service_name}'. " f"Expected 'arize' or 'phoenix'.")
    return {"target": "none", "project_name": project_name}


# OTLP resource attribute Arize ingest maps to models.project_type.
# FromString accepts only application | harness | experiment.
ARIZE_PROJECT_TYPE_KEY = "arize.project.type"
ARIZE_PROJECT_TYPE_HARNESS = "harness"


def _inject_project_attr(span_dict: dict, key: str, value: str, per_span: bool = False) -> dict:
    """Return a copy of span_dict with {key: value} added as a resource
    attribute on every resource in resourceSpans.

    With per_span=True the attribute is also appended to each individual
    span's attributes (required by Arize AX, which reads the project off each
    span rather than the resource). Copies only the mutated path (payloads
    carry full prompt and tool output text, so a deep copy would be
    O(payload) per send); untouched span data is shared with the original,
    which is never mutated.
    """
    attr = {"key": key, "value": _to_otlp_attr_value(value)}

    def _with_attr(owner: dict) -> dict:
        return {**owner, "attributes": [*owner.get("attributes", []), attr]}

    new_resource_spans = []
    for rs in span_dict.get("resourceSpans", []):
        new_rs = {**rs, "resource": _with_attr(rs.get("resource", {}))}
        if per_span:
            new_rs["scopeSpans"] = [
                {**ss, "spans": [_with_attr(span) for span in ss.get("spans", [])]} for ss in rs.get("scopeSpans", [])
            ]
        new_resource_spans.append(new_rs)
    return {**span_dict, "resourceSpans": new_resource_spans}


def _inject_arize_project_name(span_dict: dict, project_name: str) -> dict:
    """Arize AX (not Phoenix) requires arize.project.name on each span, not just the resource."""
    return _inject_project_attr(
        span_dict,
        key="arize.project.name",
        value=project_name,
        per_span=True,
    )


def _inject_arize_project_type(span_dict: dict) -> dict:
    """Arize AX stores this resource attribute as models.project_type. Phoenix does not use it."""
    return _inject_project_attr(
        span_dict,
        key=ARIZE_PROJECT_TYPE_KEY,
        value=ARIZE_PROJECT_TYPE_HARNESS,
    )


def _inject_openinference_project_resource_attr(span_dict: dict, project_name: str) -> dict:
    """Phoenix routes OTLP-ingested spans to a project via this resource attribute."""
    return _inject_project_attr(
        span_dict,
        key="openinference.project.name",
        value=project_name,
    )


def _post_otlp(url: str, body: bytes, headers: dict, label: str) -> bool:
    """POST an encoded OTLP payload, logging failures. Returns True on 2xx."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace")
        except Exception:
            detail = ""
        error(f"{label} send failed: HTTP {e.code}: {detail or e.reason}")
        return False
    except Exception as e:
        error(f"{label} send failed: {e}")
        return False


def _extract_span_name(span_dict: dict) -> str:
    """Extract the first span name from an OTLP payload."""
    try:
        return span_dict["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"]
    except (KeyError, IndexError, TypeError):
        return "unknown"


def _span_service_name(span_dict: dict) -> str:
    for resource in span_dict.get("resourceSpans", []):
        for attr in resource.get("resource", {}).get("attributes", []):
            if attr.get("key") == "service.name":
                name = attr.get("value", {}).get("stringValue", "")
                if name:
                    return name
    return ""


def _is_export_boundary(value: object) -> bool:
    return type(value) is int and value >= 0


def _trace_export_settings(harness: str) -> tuple[bool, int]:
    """Read the switch and export boundary together, or raise on invalid settings."""
    from core.config import READ_MISSING, READ_OK, read_json_file

    path = trace_settings_path(harness)
    data, state = read_json_file(path)
    if state == READ_MISSING:
        return True, 0
    if state != READ_OK or not isinstance(data, dict) or not _is_env_block(data.get("env", {})):
        raise ValueError(f"Cannot read tracing settings for {harness}: {path}")
    boundary = data.get("trace_export_after_ns", 0)
    if not _is_export_boundary(boundary):
        raise ValueError(f"Invalid trace export boundary for {harness}: {path}")
    enabled = data.get("env", {}).get("ARIZE_TRACE_ENABLED", initial_trace_value()).lower() == "true"
    return enabled, boundary


def trace_export_boundary(harness: str) -> int:
    """Return the earliest eligible span start in Unix nanoseconds, or zero when unset."""
    return _trace_export_settings(harness)[1]


def _trace_export_allowed(span_dict: dict) -> bool:
    from core.constants import HARNESSES

    name = _span_service_name(span_dict)
    if name not in HARNESSES:
        return True
    try:
        enabled, boundary = _trace_export_settings(name)
    except ValueError as e:
        error(str(e))
        return False
    if not enabled:
        return False
    if not boundary:
        return True

    # Check each span once and stop at the first ineligible one. Reject the
    # entire payload so no child span is sent without its parent.
    try:
        return all(
            int(span["startTimeUnixNano"]) >= boundary
            for resource in span_dict["resourceSpans"]
            for scope in resource["scopeSpans"]
            for span in scope["spans"]
        )
    except (KeyError, TypeError, ValueError):
        return False


def send_span(span_dict: dict) -> bool:
    """Send a span payload directly to the configured backend.

    Backend is resolved per harness via ``resolve_backend()``, which checks
    env vars (ARIZE_API_KEY+ARIZE_SPACE_ID, PHOENIX_ENDPOINT,
    ARIZE_PROJECT_NAME) before falling back to
    ``~/.arize/harness/config.json``. If neither path yields a complete
    backend, the span is dropped and an error is logged.

    Never raises. Returns True on success, False on failure.
    """
    try:
        if not _trace_export_allowed(span_dict):
            return True  # A deliberate discard should not be retried.
        if env.dry_run:
            log(f"[dry-run] would send span: {_extract_span_name(span_dict)}")
            return True

        if env.verbose:
            log(f"span payload: {json.dumps(span_dict)}")

        backend = resolve_backend(span_dict)
        target = backend["target"]

        if target == "phoenix":
            project = backend["project_name"]
            endpoint = backend["endpoint"]
            api_key = backend.get("api_key", "")
            # Tolerate endpoints configured as the full OTLP URL (Phoenix's
            # PHOENIX_COLLECTOR_ENDPOINT convention) — avoid /v1/traces/v1/traces.
            endpoint = endpoint.rstrip("/")
            if endpoint.endswith("/v1/traces"):
                endpoint = endpoint[: -len("/v1/traces")]
            url = f"{endpoint}/v1/traces"
            # Phoenix's OTLP HTTP endpoint only accepts binary protobuf.
            payload = _inject_openinference_project_resource_attr(span_dict, project_name=project)
            body = otlp_json_to_protobuf(payload)
            headers = {"Content-Type": "application/x-protobuf"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            return _post_otlp(url, body, headers, "Phoenix")
        elif target == "arize":
            project = backend["project_name"]
            endpoint = backend.get("endpoint", "otlp.arize.com:443")
            api_key = backend["api_key"]
            space_id = backend.get("space_id", "")

            # Inject arize.project.name into span attributes (required by Arize)
            payload = _inject_arize_project_name(span_dict, project_name=project)
            payload = _inject_arize_project_type(payload)

            # Normalize endpoint to HTTPS URL for HTTP/JSON transport
            if endpoint.startswith("http://") or endpoint.startswith("https://"):
                url = f"{endpoint.rstrip('/')}/v1/traces"
            else:
                url = f"https://{endpoint}/v1/traces"

            headers = {
                "Content-Type": "application/json",
                "authorization": f"Bearer {api_key}",
                "space_id": space_id,
            }
            return _post_otlp(url, json.dumps(payload).encode("utf-8"), headers, "Arize")
        else:
            error("No backend configured (set PHOENIX_ENDPOINT or ARIZE_API_KEY+ARIZE_SPACE_ID)")
            return False
    except Exception as e:
        error(f"send_span failed: {e}")
        return False


# --- Platform-specific lock implementation detection ---
try:
    import fcntl

    _LOCK_IMPL = "fcntl"
except ImportError:
    try:
        import msvcrt

        _LOCK_IMPL = "msvcrt"
    except ImportError:
        _LOCK_IMPL = "mkdir"


class FileLock:
    """Cross-platform file lock.

    Uses fcntl.flock on Unix, msvcrt.locking on Windows.
    Falls back to mkdir-based locking if neither is available.

    Usage:
        with FileLock(Path("/path/to/.lock"), timeout=3.0):
            # exclusive access

    The lock_path can be a file or directory path:
    - fcntl/msvcrt mode: creates/opens lock_path as a file
    - mkdir fallback: creates lock_path as a directory (matches bash behavior)
    """

    def __init__(self, lock_path: Path, timeout: float = 3.0, *, break_on_timeout: bool = True) -> None:
        self.lock_path = Path(lock_path)
        self.timeout = timeout
        self.break_on_timeout = break_on_timeout
        self._fd: Optional[IO[str]] = None
        self._method = _LOCK_IMPL

    def __enter__(self) -> "FileLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)

        if self._method == "fcntl":
            self._acquire_fcntl()
        elif self._method == "msvcrt":
            self._acquire_msvcrt()
        else:
            self._acquire_mkdir()
        return self

    def __exit__(self, *args) -> None:
        if self._method == "fcntl":
            self._release_fcntl()
        elif self._method == "msvcrt":
            self._release_msvcrt()
        else:
            self._release_mkdir()

    def _acquire_fcntl(self) -> None:
        self._fd = open(self.lock_path, "a")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    self._fd.close()
                    self._fd = None
                    if not self.break_on_timeout:
                        raise TimeoutError(f"timed out acquiring lock: {self.lock_path}")
                    # Force-acquire: remove and reopen the lock inode.
                    try:
                        self.lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    self._fd = open(self.lock_path, "a")
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                time.sleep(0.1)

    def _release_fcntl(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fd.close()
            except OSError:
                pass
            self._fd = None

    def _acquire_msvcrt(self) -> None:
        self._fd = open(self.lock_path, "a")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                msvcrt.locking(self._fd.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                return
            except (OSError, IOError):
                if time.monotonic() >= deadline:
                    self._fd.close()
                    self._fd = None
                    if not self.break_on_timeout:
                        raise TimeoutError(f"timed out acquiring lock: {self.lock_path}")
                    try:
                        self.lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    self._fd = open(self.lock_path, "a")
                    msvcrt.locking(self._fd.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                    return
                time.sleep(0.1)

    def _release_msvcrt(self) -> None:
        if self._fd is not None:
            try:
                msvcrt.locking(self._fd.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            except OSError:
                pass
            try:
                self._fd.close()
            except OSError:
                pass
            self._fd = None

    def _acquire_mkdir(self) -> None:
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.lock_path.mkdir()
                return
            except FileExistsError:
                if time.monotonic() >= deadline:
                    if not self.break_on_timeout:
                        raise TimeoutError(f"timed out acquiring lock: {self.lock_path}")
                    # Force-acquire: remove and recreate (matches bash lines 67-70)
                    try:
                        shutil.rmtree(self.lock_path)
                    except OSError:
                        pass
                    try:
                        self.lock_path.mkdir()
                    except FileExistsError:
                        pass
                    return
                time.sleep(0.1)

    def _release_mkdir(self) -> None:
        try:
            self.lock_path.rmdir()
        except OSError:
            pass


class StateManager:
    """Per-session key-value state backed by a JSON file.

    All values are stored as strings (matching bash behavior where jq
    reads/writes everything as string arguments via --arg).

    The state_file and lock_path are set by the adapter when resolving
    the session (e.g., state_<session_id>.json with .lock_<session_id>).
    """

    def __init__(
        self,
        state_dir: Path,
        state_file: "Path | None" = None,
        lock_path: "Path | None" = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_file = Path(state_file) if state_file is not None else None
        self._lock_path = Path(lock_path) if lock_path is not None else None

    def init_state(self) -> None:
        """Create state directory and file.

        If file doesn't exist, create with empty dict.
        If file exists but is corrupted, overwrite with empty dict.
        Matches bash init_state() at common.sh:49-59.
        """
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if self.state_file is None:
            return
        if not self.state_file.exists():
            self._write({})
        else:
            # Validate existing file; overwrite if corrupted
            try:
                data = self._read()
                if not isinstance(data, dict):
                    self._write({})
            except Exception:
                self._write({})

    def get(self, key: str) -> "str | None":
        """Read a value by key. Returns None if key missing or file missing.

        Does NOT acquire lock (read-only, matches bash get_state which
        doesn't call _lock_state).
        """
        data = self._read_safe()
        val = data.get(key)
        if val is None:
            return None
        return str(val)

    def set(self, key: str, value: str) -> None:
        """Set a key-value pair. Acquires lock.

        Value is always stored as string (matches bash: jq --arg v "$2").
        Uses atomic write: write to .tmp.{pid} then rename.
        """
        if self.state_file is None:
            return
        try:
            with self._lock():
                data = self._read_safe()
                data[key] = str(value)
                self._write(data)
        except Exception as e:
            error(f"set_state failed for key={key}: {e}")

    def get_all(self) -> dict:
        """Return a copy of the whole state in one read. Doesn't lock, like get()."""
        return dict(self._read_safe())

    def update(self, values: "dict[str, str]", remove: Iterable[str] = ()) -> None:
        """Set *values* and remove *remove* keys in one locked read-modify-write."""
        if self.state_file is None:
            return
        try:
            with self._lock():
                data = self._read_safe()
                for key in remove:
                    data.pop(key, None)
                data.update({key: str(value) for key, value in values.items()})
                self._write(data)
        except Exception as e:
            error(f"update_state failed: {e}")

    def delete(self, key: str) -> None:
        """Remove a key. No-op if missing. Acquires lock."""
        if self.state_file is None:
            return
        try:
            with self._lock():
                data = self._read_safe()
                data.pop(key, None)
                self._write(data)
        except Exception as e:
            error(f"del_state failed for key={key}: {e}")

    def increment(self, key: str) -> None:
        """Increment a numeric string value. Acquires lock.

        Missing key treated as "0" -> becomes "1".
        Non-numeric value treated as 0 -> becomes "1".
        Matches bash inc_state() at common.sh:101-108.
        """
        if self.state_file is None:
            return
        try:
            with self._lock():
                data = self._read_safe()
                current = data.get(key, "0")
                try:
                    num = int(current)
                except (ValueError, TypeError):
                    num = 0
                data[key] = str(num + 1)
                self._write(data)
        except Exception as e:
            error(f"inc_state failed for key={key}: {e}")

    def _lock(self) -> FileLock:
        """Return a FileLock for this state file."""
        if self._lock_path is not None:
            return FileLock(self._lock_path)
        if self.state_file is None:
            raise RuntimeError("StateManager has neither lock_path nor state_file")
        return FileLock(self.state_file.with_suffix(".lock"))

    def _read_safe(self) -> dict:
        """Read state file, return {} on any error (missing, corrupt, permission)."""
        try:
            return self._read()
        except Exception:
            return {}

    def _read(self) -> dict:
        """Read state file, raise on error."""
        if self.state_file is None:
            return {}
        text = self.state_file.read_text(encoding="utf-8")
        data = json.loads(text)
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"State file is not a mapping: {type(data)}")
        return data

    def _write(self, data: dict) -> None:
        """Write dict to state file atomically via tmp+rename."""
        if self.state_file is None:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(f".tmp.{os.getpid()}")
        try:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(self.state_file)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise


# ── OTLP Span Building ────────────────────────────────────────────────────

# Map string kind names to OTLP SpanKind integer values.
# Case-insensitive lookup (caller passes "LLM", "TOOL", etc.)
SPAN_KIND_MAP: dict = {
    # kind 1 = SPAN_KIND_INTERNAL (used for LLM, CHAIN, TOOL, INTERNAL in OpenInference)
    "": 1,
    "llm": 1,
    "chain": 1,
    "tool": 1,
    "internal": 1,
    "span_kind_internal": 1,
    # kind 2 = SPAN_KIND_SERVER
    "server": 2,
    "span_kind_server": 2,
    # kind 3 = SPAN_KIND_CLIENT
    "client": 3,
    "span_kind_client": 3,
    # kind 4 = SPAN_KIND_PRODUCER
    "producer": 4,
    "span_kind_producer": 4,
    # kind 5 = SPAN_KIND_CONSUMER
    "consumer": 5,
    "span_kind_consumer": 5,
    # kind 0 = SPAN_KIND_UNSPECIFIED
    "unspecified": 0,
    "span_kind_unspecified": 0,
}


def _resolve_kind(kind: str) -> int:
    """Resolve a span kind string to an OTLP SpanKind integer.

    Case-insensitive lookup in SPAN_KIND_MAP. If not found and numeric, parse
    as int. Otherwise default to 1 (SPAN_KIND_INTERNAL).
    """
    lookup = SPAN_KIND_MAP.get(kind.lower())
    if lookup is not None:
        return lookup
    # Numeric string (matches bash: if [[ "$kind" =~ ^[0-9]+$ ]])
    try:
        return int(kind)
    except (ValueError, TypeError):
        return 1


def _to_otlp_attr_value(value) -> dict:
    """Convert a Python value to OTLP attribute value dict.

    Matches the jq type-detection logic in build_span:
    - bool → {"boolValue": v}          (check BEFORE int — bool is subclass of int)
    - int → {"intValue": v}
    - float with no fractional part → {"intValue": int(v)}   (matches jq: floor == value)
    - float with fractional part → {"doubleValue": v}
    - everything else → {"stringValue": str(v)}
    """
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": value}
    if isinstance(value, float):
        if value == int(value):
            return {"intValue": int(value)}
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def _attrs_to_otlp(attrs: dict) -> list:
    """Convert a flat Python dict to OTLP attribute list.

    Input:  {"session.id": "abc", "llm.token_count.prompt": 100}
    Output: [{"key": "session.id", "value": {"stringValue": "abc"}},
             {"key": "llm.token_count.prompt", "value": {"intValue": 100}}]
    """
    return [{"key": k, "value": _to_otlp_attr_value(v)} for k, v in attrs.items()]


_METADATA_KEY = "coding-harness-tracing"


def _links_metadata(links: "Findings | None") -> "dict | None":
    """Return the span's extracted links for metadata, or None when off, empty or unserializable."""
    if links is None:
        return None
    try:
        if not env.extract_enabled:
            return None
        found = links.to_metadata()
        if not found:
            return None
        json.dumps(found, allow_nan=False)
        return found
    except Exception:
        return None


def _with_package_metadata(attrs: dict, service_name: str, links: "Findings | None" = None) -> dict:
    """Return attrs with ``metadata`` carrying this package's version, user ID and extracted links. Never raises."""
    try:
        ours: dict = {"version": core.version()}
        user_id = env.get_user_id(service_name) or attrs.get("user.id")
        if user_id:
            ours["user_id"] = str(user_id)
        found = _links_metadata(links)
        if found:
            ours["links"] = found

        existing = attrs.get("metadata")
        if existing is None:
            merged: dict = {}
        elif isinstance(existing, dict):
            merged = dict(existing)
        else:
            parsed = None
            if isinstance(existing, str):
                try:
                    parsed = json.loads(existing)
                except ValueError:
                    pass
            merged = dict(parsed) if isinstance(parsed, dict) else {"value": existing}
        merged[_METADATA_KEY] = ours

        return {**attrs, "metadata": json.dumps(merged, separators=(",", ":"), sort_keys=True, allow_nan=False)}
    except Exception:
        return attrs


def build_span(
    name: str,
    kind: str,
    span_id: str,
    trace_id: str,
    parent_span_id: str = "",
    start_ms: "int | str" = 0,
    end_ms: "int | str" = 0,
    attrs: "dict | None" = None,
    service_name: str = "coding-harness-tracing",
    scope_name: str = "coding-harness-tracing",
    status_code: int = 1,
    status_message: str = "",
    links: "Findings | None" = None,
) -> dict:
    """Build an OTLP JSON span payload.

    Returns a dict matching the exact structure produced by core/common.sh:build_span().

    Timestamp handling: start_ms and end_ms are in milliseconds. The OTLP format
    requires nanoseconds as strings. Bash appends "000000" (line 312):
        "startTimeUnixNano":"${start}000000"
    Python does the same: f"{int(start_ms)}000000"

    If end_ms is empty/None/0, defaults to start_ms (matches bash: end="${7:-$start}").

    ``links`` holds links found in this span's own text; they go under ``links`` in the metadata
    object only while ``ARIZE_EXTRACT`` is on.
    """
    attrs = {} if attrs is None else dict(attrs)
    for k, v in env.custom_attributes(service_name).items():
        attrs.setdefault(k, v)
    attrs = _with_package_metadata(attrs, service_name, links)

    start = int(start_ms) if start_ms else 0
    end = int(end_ms) if end_ms else start

    kind_value = _resolve_kind(kind or "")

    status: dict = {"code": status_code}
    if status_message:
        status["message"] = status_message

    span_obj = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": kind_value,
        "startTimeUnixNano": f"{start}000000",
        "endTimeUnixNano": f"{end}000000",
        "attributes": _attrs_to_otlp(attrs),
        "status": status,
    }

    # parentSpanId only included if non-empty (matches bash conditional)
    if parent_span_id:
        span_obj["parentSpanId"] = parent_span_id

    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service_name}}]},
                "scopeSpans": [{"scope": {"name": scope_name}, "spans": [span_obj]}],
            }
        ]
    }


def build_multi_span(
    span_payloads: list,
    service_name: str = "coding-harness-tracing",
    scope_name: str = "coding-harness-tracing",
) -> dict:
    """Merge multiple build_span() outputs into a single resourceSpans payload.

    Extracts the span object from each payload's
    resourceSpans[0].scopeSpans[0].spans[0] and combines them under
    one resource/scope envelope.

    Returns {} if no valid spans found (matches bash: echo "{}"; return 1).
    """
    spans = []
    for payload in span_payloads:
        try:
            span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            spans.append(span)
        except (KeyError, IndexError, TypeError):
            continue

    if not spans:
        return {}

    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service_name}}]},
                "scopeSpans": [{"scope": {"name": scope_name}, "spans": spans}],
            }
        ]
    }
