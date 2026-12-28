# Coding Harness Tracing

Coding Harness Tracing records activity from coding harnesses and sends it to Arize AX or Phoenix.

## Language

**Coding harness**:
An application that runs a coding agent, such as Claude Code, Codex, or Gemini CLI.

**Tracing integration**:
The connection through which this project traces a coding harness. An integration can stay installed while tracing is disabled.

**Tracing hook**:
A callback registered by a tracing integration that receives a harness event, such as a session starting or a tool call ending.

**Tracing setting**:
The user's on or off choice for a tracing integration. Its scope is one harness across that user's sessions.

**Disabled period**:
The time during which tracing is off for an integration.

**Trace backfill**:
The export of traces reconstructed from earlier harness activity, for example by reading a session transcript after the activity occurred.
