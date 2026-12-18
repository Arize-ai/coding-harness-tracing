// Arize opencode tracing plugin (shim).
//
// V2 plugins default-export a definition with an id and setup(ctx). This shim
// bridges V2 session events/context to the V1-shaped snapshot expected by
// Arize's Python reconciler (`arize-harness hook opencode2`).

import { spawn } from "node:child_process"
import { appendFileSync, existsSync, renameSync, statSync } from "node:fs"
import { homedir, platform } from "node:os"
import { join } from "node:path"

function safeError(error: any): any {
  if (!error) return undefined
  if (typeof error === "string") return error
  if (typeof error !== "object") return String(error)
  const out: any = {}
  for (const key of ["type", "message", "status", "name", "code"]) {
    const value = error[key]
    if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") out[key] = value
  }
  return Object.keys(out).length ? out : undefined
}

function sanitizeUri(value: string): string {
  if (value.startsWith("data:")) return "data:redacted"
  try {
    const url = new URL(value)
    return `${url.protocol}//${url.host}${url.pathname}`
  } catch {
    return value.split(/[?#]/, 1)[0]
  }
}

function binaryPath(): string {
  const base = join(homedir(), ".arize", "harness", "venv")
  return platform() === "win32"
    ? join(base, "Scripts", "arize-hook-opencode2.exe")
    : join(base, "bin", "arize-hook-opencode2")
}
const LOG_FILE = join(homedir(), ".arize", "harness", "logs", "opencode2-plugin.log")
const LOG_MAX_BYTES = 5 * 1024 * 1024

function debugLog(message: string, extra?: Record<string, unknown>): void {
  try {
    if (existsSync(LOG_FILE) && statSync(LOG_FILE).size > LOG_MAX_BYTES) {
      renameSync(LOG_FILE, `${LOG_FILE}.1`)
    }
    const suffix = extra && Object.keys(extra).length ? ` ${JSON.stringify(extra)}` : ""
    appendFileSync(LOG_FILE, `${new Date().toISOString()} ${message}${suffix}\n`)
  } catch {
    /* logging must never affect the host */
  }
}

function forward(payload: unknown): void {
  try {
    const child = spawn(binaryPath(), [], {
      stdio: ["pipe", "ignore", "ignore"],
      detached: true,
    })
    child.on("error", (err: any) => debugLog("spawn_error", { error: String(err?.message ?? err) }))
    child.stdin?.on("error", (err: any) => debugLog("stdin_error", { error: String(err?.message ?? err) }))
    child.stdin?.write(JSON.stringify(payload))
    child.stdin?.end()
    child.unref()
  } catch (err: any) {
    /* fail-soft: tracing must never break the host */
    debugLog("forward_exception", { error: String(err?.message ?? err) })
  }
}

function toolContentText(content: unknown): string {
  if (!Array.isArray(content)) return ""
  return content
    .map((c: any) => {
      if (!c || typeof c !== "object") return ""
      if (c.type === "text" && typeof c.text === "string") return c.text
      if (c.type === "file") return `[file: ${c.name || c.uri || "attachment"}]`
      return ""
    })
    .filter(Boolean)
    .join("\n")
}

function mapToolPart(tool: any, message: any, sessionID: string): any {
  const state = tool?.state && typeof tool.state === "object" ? tool.state : {}
  const status = state.status
  const mappedState: any = {
    status,
    input: state.input ?? {},
  }
  if (state.metadata && typeof state.metadata === "object") mappedState.metadata = state.metadata
  if (status === "completed") mappedState.output = toolContentText(state.content)
  if (status === "error") {
    const safe = safeError(state.error)
    const rawMessage = typeof safe === "string" ? safe : safe ? JSON.stringify(safe) : ""
    const rawContent = toolContentText(state.content)
    mappedState.error = [rawMessage, rawContent].filter(Boolean).join("\n") || "error"
  }
  mappedState.time = {
    start: tool?.time?.ran ?? tool?.time?.created ?? null,
    end: tool?.time?.completed ?? null,
  }
  return {
    type: "tool",
    tool: tool?.name ?? "unknown",
    callID: tool?.id ?? "",
    messageID: message?.id ?? "",
    sessionID,
    state: mappedState,
  }
}

// File attachment payloads can be large base64 blobs. Preserve metadata useful
// for debugging without forwarding the binary/base64 contents to Phoenix.
const DEFAULT_ATTACHMENT_TEXT_LIMIT = 0
const MAX_ATTACHMENT_TEXT_LIMIT = 1024 * 1024

function attachmentCaptureEnabled(): boolean {
  const raw = process.env.ARIZE_OPENCODE2_CAPTURE_ATTACHMENTS
  return raw !== undefined && ["1", "true", "yes", "on"].includes(raw.trim().toLowerCase())
}

function contextCaptureEnabled(): boolean {
  const raw = process.env.ARIZE_OPENCODE2_CAPTURE_CONTEXT
  return raw !== undefined && ["1", "true", "yes", "on"].includes(raw.trim().toLowerCase())
}

function attachmentTextLimit(): number {
  const raw = process.env.ARIZE_OPENCODE2_ATTACHMENT_TEXT_MAX_CHARS
  if (raw === undefined || raw.trim() === "") return DEFAULT_ATTACHMENT_TEXT_LIMIT
  const parsed = Number.parseInt(raw, 10)
  if (!Number.isFinite(parsed) || parsed < 0) return DEFAULT_ATTACHMENT_TEXT_LIMIT
  return Math.min(parsed, MAX_ATTACHMENT_TEXT_LIMIT)
}

function mapAttachment(file: any): any {
  const source = file?.source && typeof file.source === "object" ? file.source : {}
  const data = typeof file?.data === "string" ? file.data : ""
  const mime = typeof file?.mime === "string" ? file.mime : ""
  const out: any = {
    mime,
    source_type: typeof source.type === "string" ? source.type : "unknown",
    bytes: data ? Math.floor((data.length * 3) / 4) : 0,
  }
  if (typeof file?.name === "string") out.name = file.name
  if (typeof file?.description === "string") out.description = file.description
  if (source.type === "uri" && typeof source.uri === "string") out.uri = sanitizeUri(source.uri)
  const isTextMime =
    /^text\//i.test(mime) || /^application\/(json|xml|yaml|x-yaml|javascript|x-sh|sql|toml)$/i.test(mime)
  const limit = attachmentTextLimit()
  if (limit > 0 && source.type === "inline" && data && isTextMime) {
    try {
      const text = Buffer.from(data, "base64").toString("utf8")
      out.text = text.length > limit ? `${text.slice(0, limit)}\n[truncated]` : text
    } catch {
      /* fail-soft: keep metadata only */
    }
  }
  return out
}

// The Python reconciler expects the V1 SDK snapshot shape:
// [{ info: V1MessageInfo, parts: V1Part[] }, ...].
// OpenCode V2 returns flattened typed messages with `type` and assistant
// `content` arrays, so translate them here.
function mapMessages(messages: any[], sessionID: string): any[] {
  const out: any[] = []
  let lastUserID = ""

  for (const msg of messages || []) {
    if (!msg || typeof msg !== "object") continue

    if (msg.type === "user") {
      lastUserID = msg.id || ""
      const info: any = {
        id: msg.id,
        sessionID,
        role: "user",
        time: msg.time || {},
      }
      if (msg.agent) info.agent = msg.agent
      if (attachmentCaptureEnabled() && Array.isArray(msg.files) && msg.files.length) {
        info.files = msg.files.map(mapAttachment)
      }
      if (attachmentCaptureEnabled() && Array.isArray(msg.agents) && msg.agents.length) {
        info.agents = msg.agents.map((a: any) => ({
          ...(typeof a?.name === "string" ? { name: a.name } : {}),
        }))
      }
      if (attachmentCaptureEnabled() && Array.isArray(msg.skills) && msg.skills.length) {
        info.skills = msg.skills.map((s: any) => ({
          ...(typeof s?.id === "string" ? { id: s.id } : {}),
          ...(typeof s?.name === "string" ? { name: s.name } : {}),
        }))
      }
      out.push({
        info,
        parts: [{ type: "text", text: msg.text || "", sessionID }],
      })
      continue
    }

    if (msg.type !== "assistant") continue

    const parts: any[] = []
    for (const content of msg.content || []) {
      if (!content || typeof content !== "object") continue
      if (content.type === "text") {
        parts.push({ type: "text", text: content.text || "", sessionID })
      } else if (content.type === "reasoning") {
        parts.push({
          type: "reasoning",
          text: content.text || "",
          ...(content.time ? { time: content.time } : {}),
          sessionID,
        })
      } else if (content.type === "tool") {
        parts.push(mapToolPart(content, msg, sessionID))
      }
    }

    const tokens = msg.tokens && typeof msg.tokens === "object" ? msg.tokens : {}
    const cache = tokens.cache && typeof tokens.cache === "object" ? tokens.cache : {}
    out.push({
      info: {
        id: msg.id,
        sessionID,
        role: "assistant",
        parentID: lastUserID || undefined,
        time: msg.time || {},
        modelID: msg.model?.id,
        providerID: msg.model?.providerID,
        agent: msg.agent,
        cost: msg.cost ?? 0,
        tokens: {
          input: tokens.input ?? 0,
          output: tokens.output ?? 0,
          reasoning: tokens.reasoning ?? 0,
          cache: { read: cache.read ?? 0, write: cache.write ?? 0 },
        },
        ...(msg.error ? { error: safeError(msg.error) } : {}),
      },
      parts,
    })
  }
  return out
}

function childSessionID(part: any): string {
  const state = part?.state
  if (!state || typeof state !== "object") return ""
  if (part?.type !== "tool") return ""
  if (!["task", "subagent", "subtask"].includes(part.tool)) return ""
  const metadata = state.metadata && typeof state.metadata === "object" ? state.metadata : {}
  const id = metadata.sessionId ?? metadata.sessionID ?? metadata.session_id
  return typeof id === "string" ? id : ""
}

export default {
  id: "arize-tracing",
  async setup(ctx: any) {
    const controller = new AbortController()
    const requestContexts = new Map<string, any>()
    debugLog("plugin_setup", { directory: ctx?.location?.directory ?? null })

    if (contextCaptureEnabled()) {
      try {
        await ctx.session.hook("context", (event: any) => {
          try {
            const sessionID = event?.sessionID
            if (!sessionID) return
            const data: any = {}
            if (Array.isArray(event.system) && event.system.length) data.system = event.system
            if (event.tools && typeof event.tools === "object" && Object.keys(event.tools).length) data.tools = event.tools
            if (Object.keys(data).length) requestContexts.set(sessionID, JSON.parse(JSON.stringify(data)))
          } catch (err: any) {
            debugLog("context_hook_error", { error: String(err?.message ?? err) })
          }
        })
      } catch (err: any) {
        debugLog("context_hook_unavailable", { error: String(err?.message ?? err) })
      }
    }

    async function snapshot(
      sessionID: string,
      kind: "reconcile" | "close",
      executionError?: unknown,
    ): Promise<void> {
      if (!sessionID) return
      try {
        const sessionInfo = await ctx.session.get({ sessionID })
        if (!sessionInfo || sessionInfo.parentID) return
        const rawMessages = await ctx.session.context({ sessionID })
        if (!Array.isArray(rawMessages)) return
        const messages = mapMessages(rawMessages, sessionID)

        const children: any[] = []
        const seen = new Set<string>()
        const addChildren = async (msgs: any[], parentSessionID: string) => {
          for (const message of msgs) {
            for (const part of message?.parts ?? []) {
              const childID = childSessionID(part)
              if (!childID || seen.has(childID)) continue
              seen.add(childID)
              try {
                const info = await ctx.session.get({ sessionID: childID })
                if (!info || info.parentID !== parentSessionID) continue
                const childRaw = await ctx.session.context({ sessionID: childID })
                if (!Array.isArray(childRaw)) continue
                const childMessages = mapMessages(childRaw, childID)
                children.push({
                  sessionID: childID,
                  parentSessionID: info.parentID,
                  parentCallID: part.callID ?? "",
                  info,
                  messages: childMessages,
                  ...(requestContexts.has(childID) ? { requestContext: requestContexts.get(childID) } : {}),
                })
                await addChildren(childMessages, childID)
              } catch (err: any) {
                /* fail-soft: preserve root snapshot if a child vanished */
                debugLog("child_snapshot_error", {
                  sessionID,
                  childID,
                  error: String(err?.message ?? err),
                })
              }
            }
          }
        }
        await addChildren(messages, sessionID)

        debugLog("snapshot", {
          kind,
          sessionID,
          messages: messages.length,
          children: children.length,
        })
        const payload: any = { type: kind, sessionID, messages, childSessions: children }
        if (requestContexts.has(sessionID)) payload.requestContext = requestContexts.get(sessionID)
        if (executionError !== undefined) payload.executionError = safeError(executionError) ?? "execution failed"
        forward(payload)
      } catch (err: any) {
        /* fail-soft */
        debugLog("snapshot_error", {
          kind,
          sessionID,
          error: String(err?.message ?? err),
        })
      }
    }

    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({
          types: [
            "session.step.ended",
            "session.execution.succeeded",
            "session.execution.failed",
            "session.idle",
          ],
          signal: controller.signal,
        })) {
          try {
            const sessionID = event?.data?.sessionID
            if (!sessionID) continue
            debugLog("event", { type: event.type, sessionID })
            if (event.type === "session.step.ended") {
              await snapshot(sessionID, "reconcile")
            } else if (event.type === "session.execution.failed") {
              await snapshot(sessionID, "close", event?.data?.error ?? "execution failed")
            } else {
              await snapshot(sessionID, "close")
            }
          } catch (err: any) {
            /* fail-soft */
            debugLog("event_error", {
              type: event?.type ?? "unknown",
              error: String(err?.message ?? err),
            })
          }
        }
      } catch (err: any) {
        if (!controller.signal.aborted) {
          debugLog("subscription_error", { error: String(err?.message ?? err) })
        }
      }
    })()

    return () => {
      controller.abort()
      debugLog("plugin_cleanup")
    }
  },
}
