// @bun
// src/skills.ts
var REQUIRED_SKILLS = [
  "titan-memory-workflow",
  "titan-doctor-workflow",
  "titan-cluster-graph-workflow",
  "titan-patterns-workflow",
  "memory-sync"
];

// src/namespace.ts
import { homedir } from "os";
import { basename, dirname, join, resolve } from "path";
function namespaceEnvironment() {
  const env = process.env;
  const inherited = env.TITAN_HOME?.trim() || "";
  const namedAgent = env.TITAN_AGENT_NAME?.trim();
  const inAgents = Boolean(inherited) && basename(dirname(inherited)) === "agents";
  const foreign = namedAgent && namedAgent !== "opencode" || inAgents && basename(inherited) !== "opencode";
  const shared = env.TITAN_SHARED_HOME || (inAgents ? dirname(dirname(inherited)) : join(homedir(), ".titan"));
  const home = resolve(inherited && !foreign ? inherited : join(shared, "agents", "opencode"));
  const spool = !foreign && env.TITAN_SPOOL_DIR?.trim();
  return {
    TITAN_AGENT_NAME: "opencode",
    TITAN_HOME: home,
    TITAN_BASE_DIR: home,
    TITAN_SPOOL_DIR: resolve(spool || join(home, "traces"))
  };
}

// src/server.ts
import { spawn } from "child_process";
import { readFileSync } from "fs";
import { dirname as dirname3, join as join3 } from "path";
import { fileURLToPath } from "url";

// src/secret_detector.ts
var rules = [
  ["private_key", new RegExp("-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----(?:[\\s\\S]*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|[\\s\\S]*)", "g")],
  ["url_credentials", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))[a-z][a-z0-9+.-]*://[^\\s/@:]*:[^\\s/@]+@[^\\s]+", "gi")],
  ["slack_webhook", new RegExp("https://hooks\\.slack\\.com/services/[A-Za-z0-9/_-]+", "g")],
  ["google", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))AIza[A-Za-z0-9_-]{20,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["github", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,})(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["gitlab", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))glpat-[A-Za-z0-9_-]{10,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["huggingface", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))hf_[A-Za-z0-9]{10,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["sendgrid", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))SG\\.[A-Za-z0-9_-]{10,}\\.[A-Za-z0-9_-]{10,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["twilio", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))SK[0-9a-fA-F]{32}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["telegram", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))[0-9]{7,12}:[A-Za-z0-9_-]{30,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["aws_access", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))(?:AKIA|ASIA)[A-Z0-9]{16}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["slack", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))xox[baprs]-[A-Za-z0-9-]{10,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["npm", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))npm_[A-Za-z0-9]{20,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["notion", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))(?:ntn_|secret_)[A-Za-z0-9]{12,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["api_key", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))sk[-_][A-Za-z0-9_-]{8,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["jwt", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))eyJ[A-Za-z0-9_-]{10,}\\.[A-Za-z0-9_-]{10,}\\.[A-Za-z0-9_-]{10,}(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "g")],
  ["authorization", new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))(?:Bearer|bearer|BEARER|Basic|BASIC)\\s+(?:(?=[A-Za-z0-9._~+/=-]*(?:[0-9+/=]|[a-z][A-Z]))[A-Za-z0-9._~+/=-]{8,}|[A-Za-z0-9._~+/=-]{16,})", "g")],
  ["credential", new RegExp(`((?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))(?:[A-Za-z0-9_-]*(?:api[_-]?key|access[_-]?key|client[_-]?key|private[_-]?key|token|secret|password|passphrase|credential|pwd)[A-Za-z0-9_-]*)["']?\\s*(?:[:=]|(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))is(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_])))\\s*)(?!["']?\\[redacted\\])("[^"\\n]*"|'[^'\\n]*'|[^\\s"'\`,;}{\\[\\]]+)`, "gi")]
];
var token = new RegExp("(?<![A-Za-z0-9_+/=-])[A-Za-z0-9_+/=-]{20,}(?![A-Za-z0-9_+/=-])", "g");
var card = new RegExp("(?<![0-9A-Za-z-])(?:[0-9][ -]?){13,19}(?![0-9A-Za-z])", "g");
var hashContext = new RegExp("(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))(?:commit|sha(?:1|256|384|512)?|hash|checksum|digest|integrity)(?:(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])(?=[A-Za-z0-9_]))", "i");
var sensitive = new RegExp("(?:token|secret|password|api[_-]?key|(?:^|[_-])auth(?:[_-]|$)|authorization|cookie|credential|private[_-]?key|access[_-]?key|client[_-]?key)", "i");
var metric = new RegExp("^(?:(?:(?:input|output|prompt|completion|total|max|min|cached|reasoning)[_-]?)?tokens(?:[_-]?(?:used|count|usage|limit|remaining|total))?|tokens?[_-]?(?:count|usage|limit|used|remaining))$", "i");
var structural = new RegExp("(?:^id$|_id$|_ids$|_hash$|_checksum$|(?:^|_)path$|^cwd$)", "i");
var proseValue = new RegExp("^(?:important|required|necessary|needed|missing|unknown|known|correct|wrong|valid|invalid|secure|strong|weak|safe|unsafe|enabled|disabled|stored|set|empty|optional|public|private|protected|available|unavailable|configured|provided|supplied|managed|defined|saved|used|generated|expired|rotated|compromised|encrypted|hidden|exposed|not)$", "i");
var secretContext = new RegExp("(?:token|secret|password|api[_-]?key|credential)", "i");
var codeValue = new RegExp("^(?:=.*|[-+]?[0-9]+(?:\\.[0-9]+)?|[A-Za-z_$][A-Za-z_$]*(?:\\.[A-Za-z_$][A-Za-z0-9_$]*)*(?:\\(.*)?)$");
var envName = new RegExp("^[A-Z0-9_]*[A-Z][A-Z0-9_]*$");
var uuidHex = new RegExp("^[0-9a-f]{12}[1-8][0-9a-f]{3}[89ab][0-9a-f]{15}$", "i");
var awsSecret = new RegExp("^(?=.*[A-Z])(?=.*[a-z])(?=.*[0-9])[A-Za-z0-9/+]{40}$");
var wordPrefix = new RegExp("[^\\s\\\"'`()<>\\[\\]{}]*$");
var BLOCKED = "[credential blocked]";
function entropy(value) {
  const counts = new Map;
  for (const char of value)
    counts.set(char, (counts.get(char) || 0) + 1);
  let result = 0;
  for (const n of counts.values()) {
    const p = n / value.length;
    result -= p * Math.log2(p);
  }
  return result;
}
function luhn(value) {
  const digits = value.replace(/\D/g, "").split("").map(Number);
  if (digits.length < 13 || digits.length > 19 || new Set(digits).size === 1)
    return false;
  let total = 0;
  for (let i = 0;i < digits.length; i++) {
    let digit = digits[digits.length - i - 1];
    if (i % 2) {
      digit *= 2;
      if (digit > 9)
        digit -= 9;
    }
    total += digit;
  }
  return total % 10 === 0;
}
function benignCredential(label, value) {
  const name = (/^[A-Za-z0-9_-]*/.exec(label) || [""])[0];
  if (metric.test(name))
    return true;
  if (/(?<![A-Za-z0-9_])is\s*$/i.test(label))
    return proseValue.test(value.replace(/^["'.,!?]+|["'.,!?]+$/g, "")) || codeValue.test(value);
  if (value.startsWith('"') || value.startsWith("'") || envName.test(name))
    return false;
  return codeValue.test(value);
}
function benignToken(value, text, start) {
  const prefix = text.slice(Math.max(0, start - 40), start);
  const word = (wordPrefix.exec(text.slice(Math.max(0, start - 200), start)) || [""])[0];
  if (value.startsWith("/") || /(?:^|=)(?:\/|\.\/|\.\.\/)/.test(value) || "abcdefghijklmnopqrstuvwxyz".includes(value.toLowerCase()) || hashContext.test(prefix))
    return true;
  if (word.endsWith(".") || word.endsWith("/") || word.includes("://") || word.includes(";base64,") || /^sha(?:256|384|512)-/i.test(value) || value.includes("/") && !awsSecret.test(value))
    return true;
  if (/^[0-9a-f]{40}$/i.test(value))
    return true;
  return uuidHex.test(value) && !secretContext.test(prefix);
}
function cleanText(input, checkEntropy = true) {
  let count = 0;
  let result = input;
  for (const [kind, pattern] of rules)
    result = result.replace(pattern, (...args) => {
      if (kind === "credential" && benignCredential(String(args[1]), String(args[2])))
        return String(args[0]);
      count++;
      return (kind === "credential" ? String(args[1]) : "") + "[REDACTED]";
    });
  result = result.replace(card, (match) => {
    if (!luhn(match))
      return match;
    count++;
    return "[REDACTED]";
  });
  if (checkEntropy)
    result = result.replace(token, (match, offset, entire) => {
      if (benignToken(match, entire, offset))
        return match;
      const hex = /^[0-9a-f]+$/i.test(match);
      if (hex && match.length >= 32 && entropy(match.toLowerCase()) >= 3 || !hex && match.length >= 20 && entropy(match) >= 4) {
        count++;
        return "[REDACTED]";
      }
      return match;
    });
  return { text: result, count };
}
function cleanValue(value, keyHint = "") {
  if (typeof value === "string") {
    const result2 = cleanText(value, !structural.test(keyHint));
    return { value: result2.text, count: result2.count };
  }
  if (Array.isArray(value)) {
    const results = value.map((item) => cleanValue(item, keyHint));
    return { value: results.map((result2) => result2.value), count: results.reduce((sum, result2) => sum + result2.count, 0) };
  }
  if (value === null || typeof value !== "object")
    return { value, count: 0 };
  const result = {};
  let count = 0;
  for (const [key, item] of Object.entries(value)) {
    if (!metric.test(key) && (key.toLowerCase() === "key" || sensitive.test(key)) && item !== null && item !== "" && item !== "[REDACTED]" && item !== "[redacted]" && item !== BLOCKED) {
      result[key] = "[REDACTED]";
      count++;
    } else {
      const nested = cleanValue(item, key);
      result[key] = nested.value;
      count += nested.count;
    }
  }
  return { value: result, count };
}
function redact(value) {
  const result = cleanValue(value);
  return strictMode() && result.count ? BLOCKED : result.value;
}
function strictMode() {
  return (process.env.TITAN_SECRET_MODE || "").trim().toLowerCase() === "strict";
}
function isBlocked(value) {
  if (value === BLOCKED)
    return true;
  if (Array.isArray(value))
    return value.some(isBlocked);
  return value !== null && typeof value === "object" && Object.values(value).some(isBlocked);
}
// src/capture.ts
import { constants, closeSync, fchmodSync, fstatSync, lstatSync, mkdirSync, openSync, renameSync, unlinkSync, writeSync } from "fs";
import { createHash, randomUUID } from "crypto";
import { dirname as dirname2, join as join2 } from "path";
var SOURCE = "opencode";
var MAX_OUTPUT_CHARS = 1200;
var MAX_ERROR_CHARS = 600;
var MAX_ARGS_SERIALIZED_CHARS = 4000;
var MAX_DEDUPE_SESSIONS = 64;
var MAX_SYNC_ATTEMPTS = 3;
var batchSequence = 0;
function shouldSynchronize(event) {
  const type = String(event?.type || "");
  if (type === "session.idle")
    return true;
  if (type === "message.updated") {
    const info = event?.properties?.info || {};
    if (info.role === "user")
      return true;
    if (info.role !== "assistant" || info.error || info.time?.completed === undefined)
      return false;
    return String(info.finish || "").trim().toLowerCase() !== "tool-calls";
  }
  if (type === "message.part.updated") {
    const part = event?.properties?.part || {};
    const status = String(part.state?.status || "").toLowerCase();
    return part.type === "tool" && (status === "completed" || status === "error");
  }
  return false;
}
function text(value) {
  if (typeof value === "string")
    return value;
  if (value === undefined || value === null)
    return "";
  try {
    return JSON.stringify(value, (_key, nested) => typeof nested === "bigint" ? String(nested) : nested);
  } catch {
    return String(value);
  }
}
function compact(value, limit = MAX_OUTPUT_CHARS) {
  const normalized = text(value).replace(/\s+/g, " ").trim();
  if (normalized.length <= limit)
    return normalized;
  return `${normalized.slice(0, Math.max(0, limit - 3)).trimEnd()}...`;
}
function retryDelay(attempt) {
  return new Promise((resolve2) => setTimeout(resolve2, 25 * attempt));
}
function resolveSessionId(event) {
  const properties = event?.properties || {};
  const info = properties.info || {};
  const part = properties.part || {};
  const candidates = [
    properties.sessionID,
    properties.sessionId,
    info.sessionID,
    info.sessionId,
    part.sessionID,
    part.sessionId,
    event.sessionID,
    event.sessionId
  ];
  for (const candidate of candidates) {
    if (typeof candidate === "string" && candidate.trim())
      return candidate.trim();
  }
  return "";
}
function isTitanTool(name) {
  if (typeof name !== "string")
    return false;
  return /(?:^|[^a-z0-9])titan[-_]memory(?:[^a-z0-9]|$)/i.test(name);
}
function textParts(record) {
  return (Array.isArray(record.parts) ? record.parts : []).filter((part) => part?.type === "text" && !part.synthetic && !part.ignored && typeof part.text === "string").map((part) => part.text.trim()).filter(Boolean).join(`
`);
}
function eventBase(sessionId, eventId, eventType, payload) {
  const safePayload = redact(payload);
  const blocked = isBlocked(safePayload);
  return {
    session_id: sessionId,
    event_id: eventId,
    event_type: blocked ? "credential_blocked" : eventType,
    ts: new Date().toISOString(),
    schema_version: "v1",
    payload: blocked ? { blocked: true } : safePayload
  };
}
function messageEvents(sessionId, records) {
  const events = [];
  for (const record of records) {
    const info = record?.info || {};
    const id = typeof info.id === "string" ? info.id : "";
    if (!id)
      continue;
    const content = textParts(record);
    if (!content)
      continue;
    if (info.role === "user") {
      events.push(eventBase(sessionId, `opencode:message:${id}:user`, "user_message", {
        source: SOURCE,
        raw_type: "message.updated",
        message_id: id,
        content
      }));
      continue;
    }
    if (info.role !== "assistant" || info.error)
      continue;
    const finish = typeof info.finish === "string" ? info.finish.trim().toLowerCase() : "";
    if (finish === "tool-calls")
      continue;
    if (info.time?.completed === undefined)
      continue;
    events.push(eventBase(sessionId, `opencode:message:${id}:assistant`, "assistant_message", {
      source: SOURCE,
      raw_type: "message.updated",
      message_id: id,
      parent_id: typeof info.parentID === "string" ? info.parentID : undefined,
      finish: finish || undefined,
      content
    }));
  }
  return events;
}
function toolEvents(sessionId, records) {
  const events = [];
  for (const record of records) {
    const info = record?.info || {};
    for (const part of Array.isArray(record?.parts) ? record.parts : []) {
      if (part?.type !== "tool")
        continue;
      const state = part.state || {};
      const status = String(state.status || "").toLowerCase();
      if (status !== "completed" && status !== "error")
        continue;
      if (isTitanTool(part.tool))
        continue;
      const partId = typeof part.id === "string" ? part.id : "";
      const callId = typeof part.callID === "string" ? part.callID : "";
      if (!partId || !callId || typeof part.tool !== "string" || !part.tool.trim())
        continue;
      const output = status === "completed" ? state.output : undefined;
      const error = status === "error" ? state.error : undefined;
      events.push(eventBase(sessionId, `opencode:tool:${partId}:${callId}`, "tool_execution", {
        source: SOURCE,
        raw_type: "message.part.updated",
        tool: part.tool,
        call_id: callId,
        part_id: partId,
        message_id: typeof info.id === "string" ? info.id : undefined,
        status: status === "error" ? "error" : "success",
        args: boundedArgs(state.input || {}),
        output: output === undefined ? undefined : compact(redact(output)),
        error: error === undefined ? undefined : compact(redact(error), MAX_ERROR_CHARS)
      }));
    }
  }
  return events;
}
function boundedArgs(value) {
  const sanitized = redact(value);
  let serialized = "";
  try {
    serialized = JSON.stringify(sanitized);
  } catch {
    serialized = text(sanitized);
  }
  if (serialized.length <= MAX_ARGS_SERIALIZED_CHARS)
    return sanitized;
  return { excerpt: compact(serialized, MAX_ARGS_SERIALIZED_CHARS - 20) };
}
function latestStableMessageId(records) {
  for (let index = records.length - 1;index >= 0; index -= 1) {
    const info = records[index]?.info || {};
    if (typeof info.id !== "string" || !info.id.trim())
      continue;
    if (info.role === "user")
      return info.id;
    const finish = typeof info.finish === "string" ? info.finish.trim().toLowerCase() : "";
    if (info.role === "assistant" && !info.error && info.time?.completed !== undefined && finish !== "tool-calls")
      return info.id;
  }
  return "";
}
function idleEvent(sessionId, records) {
  const anchor = latestStableMessageId(records);
  if (!anchor)
    return;
  return eventBase(sessionId, `opencode:idle:${anchor}`, "session_idle", {
    source: SOURCE,
    raw_type: "session.idle",
    anchor_message_id: anchor
  });
}
function privateDirectory(directory) {
  mkdirSync(dirname2(directory), { recursive: true, mode: 448 });
  try {
    mkdirSync(directory, { mode: 448 });
  } catch (error) {
    if (error.code !== "EEXIST")
      throw error;
  }
  if (lstatSync(directory).isSymbolicLink())
    throw new Error(`Refusing symbolic link: ${directory}`);
  if (process.platform === "win32")
    return;
  const fd = openSync(directory, constants.O_RDONLY | (constants.O_NOFOLLOW || 0));
  try {
    const info = fstatSync(fd);
    if (!info.isDirectory() || info.uid !== process.geteuid?.())
      throw new Error(`Unsafe directory: ${directory}`);
    if (process.platform !== "win32")
      fchmodSync(fd, 448);
  } finally {
    closeSync(fd);
  }
}
function writeBatch(sessionId, events) {
  if (events.length === 0)
    return;
  const namespace = namespaceEnvironment();
  const directory = namespace.TITAN_SPOOL_DIR;
  privateDirectory(namespace.TITAN_HOME);
  privateDirectory(directory);
  const sessionHash = createHash("sha256").update(sessionId).digest("hex").slice(0, 16);
  batchSequence = (batchSequence + 1) % 1e6;
  const createdAt = String(Date.now()).padStart(13, "0");
  const sequence = String(batchSequence).padStart(6, "0");
  const target = join2(directory, `opencode-${sessionHash}-${createdAt}-${sequence}-${randomUUID()}.jsonl`);
  const temporary = join2(directory, `.opencode-${sessionHash}-${randomUUID()}.tmp`);
  const contents = events.map((event) => {
    const cleaned = cleanValue(event);
    const safe = cleaned.value;
    if (strictMode() && (cleaned.count || isBlocked(safe)) && safe && typeof safe === "object" && !Array.isArray(safe)) {
      return `${JSON.stringify({ ...safe, event_type: "credential_blocked", payload: { blocked: true } })}
`;
    }
    return `${JSON.stringify(safe)}
`;
  }).join("");
  let fd;
  try {
    fd = openSync(temporary, "wx", 384);
    writeSync(fd, contents, undefined, "utf8");
    if (process.platform !== "win32")
      fchmodSync(fd, 384);
    closeSync(fd);
    fd = undefined;
    renameSync(temporary, target);
  } catch (error) {
    if (fd !== undefined) {
      try {
        closeSync(fd);
      } catch {}
    }
    try {
      unlinkSync(temporary);
    } catch {}
    throw error;
  }
}

class CaptureCoordinator {
  client;
  directory;
  queues = new Map;
  emitted = new Map;
  constructor(client, directory) {
    this.client = client;
    this.directory = directory;
  }
  onEvent(event) {
    if (!shouldSynchronize(event))
      return Promise.resolve();
    const type = String(event.type);
    const sessionId = resolveSessionId(event);
    if (!sessionId)
      return Promise.resolve();
    const queue = this.queues.get(sessionId) || { running: false, scheduled: false, pending: false, idlePending: false, idleSeen: false, attempts: 0 };
    queue.pending = true;
    queue.idlePending = queue.idlePending || type === "session.idle";
    this.queues.set(sessionId, queue);
    if (!queue.running && !queue.scheduled) {
      queue.scheduled = true;
      queueMicrotask(() => {
        queue.scheduled = false;
        if (!queue.running)
          this.drain(sessionId, queue);
      });
    }
    return Promise.resolve();
  }
  async drain(sessionId, queue) {
    queue.running = true;
    try {
      while (queue.pending) {
        queue.pending = false;
        const includeIdle = queue.idlePending;
        queue.idlePending = false;
        queue.idleSeen = queue.idleSeen || includeIdle;
        try {
          await this.synchronize(sessionId, includeIdle);
          queue.attempts = 0;
        } catch {
          queue.attempts += 1;
          if (queue.attempts < MAX_SYNC_ATTEMPTS) {
            queue.pending = true;
            queue.idlePending = queue.idlePending || includeIdle;
            await retryDelay(queue.attempts);
          }
        }
      }
    } finally {
      queue.running = false;
      if (queue.pending)
        this.drain(sessionId, queue);
      else if (queue.idleSeen)
        this.queues.delete(sessionId);
    }
  }
  async synchronize(sessionId, includeIdle) {
    if (!this.client.session?.messages)
      return;
    const response = await this.client.session.messages({ path: { id: sessionId }, query: { directory: this.directory } });
    if (response?.error || !Array.isArray(response?.data))
      throw new Error("OpenCode session transcript was unavailable");
    const records = response.data;
    const candidates = [...messageEvents(sessionId, records), ...toolEvents(sessionId, records)];
    const recordOrder = new Map;
    records.forEach((record, index) => {
      const id = typeof record?.info?.id === "string" ? record.info.id : "";
      if (id)
        recordOrder.set(id, index);
    });
    candidates.sort((left, right) => {
      const leftPayload = left.payload || {};
      const rightPayload = right.payload || {};
      const leftOrder = recordOrder.get(String(leftPayload.message_id || "")) ?? Number.MAX_SAFE_INTEGER;
      const rightOrder = recordOrder.get(String(rightPayload.message_id || "")) ?? Number.MAX_SAFE_INTEGER;
      return leftOrder - rightOrder;
    });
    if (includeIdle) {
      const idle = idleEvent(sessionId, records);
      if (idle)
        candidates.push(idle);
    }
    const emitted = this.emitted.get(sessionId) || new Set;
    const fresh = candidates.filter((event) => {
      const id = String(event.event_id || "");
      return Boolean(id) && !emitted.has(id);
    });
    writeBatch(sessionId, fresh);
    for (const event of fresh)
      emitted.add(String(event.event_id));
    this.emitted.delete(sessionId);
    this.emitted.set(sessionId, emitted);
    while (this.emitted.size > MAX_DEDUPE_SESSIONS) {
      const oldest = this.emitted.keys().next().value;
      if (oldest === undefined)
        break;
      this.emitted.delete(oldest);
    }
  }
}

// src/v2-capture.ts
var captureTypes = [
  "session.inbox.enqueued",
  "session.text.ended",
  "session.step.ended",
  "session.step.failed",
  "session.tool.input.started",
  "session.tool.called",
  "session.tool.success",
  "session.tool.failed",
  "session.execution.succeeded",
  "session.execution.failed",
  "session.execution.interrupted",
  "session.deleted"
];

class V2Capture {
  sessions = new Map;
  accept(event) {
    if (!("sessionID" in event.data))
      return;
    const sessionID = event.data.sessionID;
    const emit = (type, payload) => {
      const trace = eventBase(sessionID, event.id, type, { source: "opencode", raw_type: event.type, ...payload });
      trace.ts = new Date(event.created).toISOString();
      writeBatch(sessionID, [trace]);
    };
    if (event.type === "session.inbox.enqueued") {
      const { item, inboxID } = event.data;
      if (item.type === "user" && item.payload.text.trim())
        emit("user_message", { message_id: inboxID, content: item.payload.text });
      return;
    }
    if (event.type === "session.execution.succeeded" || event.type === "session.execution.failed" || event.type === "session.execution.interrupted" || event.type === "session.deleted") {
      this.sessions.delete(sessionID);
      if (event.type === "session.execution.succeeded")
        emit("session_idle", {});
      return;
    }
    if (!("assistantMessageID" in event.data))
      return;
    const messageID = event.data.assistantMessageID;
    let session = this.sessions.get(sessionID);
    if (!session)
      this.sessions.set(sessionID, session = new Map);
    let step = session.get(messageID);
    if (!step)
      session.set(messageID, step = { text: new Map, tools: new Map });
    switch (event.type) {
      case "session.text.ended":
        step.text.set(event.data.ordinal, event.data.text);
        break;
      case "session.tool.input.started":
        if (!isTitanTool(event.data.name))
          step.tools.set(event.data.id, { name: event.data.name });
        break;
      case "session.tool.called": {
        const tool = step.tools.get(event.data.id);
        if (tool)
          tool.args = boundedArgs(event.data.input);
        break;
      }
      case "session.tool.success":
      case "session.tool.failed": {
        const tool = step.tools.get(event.data.id);
        if (!tool)
          break;
        step.tools.delete(event.data.id);
        const result = event.type === "session.tool.failed" ? { status: "error", error: compact(redact(event.data.error), 600) } : { status: "success", output: compact(redact(event.data.content.filter((value) => value.type === "text").map((value) => value.text).join(`
`))) };
        emit("tool_execution", { message_id: messageID, call_id: event.data.id, tool: tool.name, args: tool.args, ...result });
        break;
      }
      case "session.step.ended":
      case "session.step.failed": {
        if (event.type === "session.step.ended" && event.data.finish !== "tool-calls" && event.data.finish !== "error") {
          const content = [...step.text.entries()].sort(([a], [b]) => a - b).map(([, text2]) => text2).join(`
`);
          if (content.trim())
            emit("assistant_message", { message_id: messageID, finish: event.data.finish, content });
        }
        session.delete(messageID);
        if (!session.size)
          this.sessions.delete(sessionID);
        break;
      }
    }
  }
}

// src/server.ts
var root = join3(dirname3(fileURLToPath(import.meta.url)), "..");
var launcher = join3(root, "scripts/titan_runtime.py");
function openProviderSetup() {
  return new Promise((resolve2, reject) => {
    const child = spawn("python3", [launcher, "configure", "--agent", "opencode"], {
      stdio: ["ignore", "pipe", "ignore"],
      env: { ...process.env, ...namespaceEnvironment() }
    });
    let line = "";
    child.once("error", reject);
    child.once("exit", (code) => reject(new Error(`Titan provider setup exited (${code}) before opening the form.`)));
    child.stdout.on("data", (chunk) => {
      line = (line + chunk.toString()).slice(-2048);
      if (line.includes("[titan] Open onboarding:")) {
        child.stdout.destroy();
        child.unref();
        resolve2();
      }
    });
  });
}
var server_default = {
  id: "titan-memory",
  async setup(ctx) {
    await ctx.mcp.transform((editor) => {
      const configured = editor.get("titan-memory");
      if (configured) {
        if (configured.type !== "local")
          return;
        const command = configured.command;
        const args = command.slice(-3).join(" ");
        const legacy = command.length === 4 && command[0] === "titan";
        const bundled = command.length === 5 && command[1] === launcher;
        if (args !== "mcp --agent opencode" || !(legacy || bundled))
          return;
      }
      editor.set("titan-memory", {
        ...configured,
        type: "local",
        command: ["python3", launcher, "mcp", "--agent", "opencode"],
        codemode: configured?.codemode ?? false,
        environment: { ...configured?.environment, ...namespaceEnvironment() },
        timeout: { startup: 180000, ...configured?.timeout }
      });
    });
    await ctx.command.transform((editor) => editor.add({
      name: "titan-setup",
      description: "Open the local Titan provider configuration form",
      execute: openProviderSetup
    }));
    const skillsRoot = join3(root, "skills");
    const skills = REQUIRED_SKILLS.map((name) => {
      const path = join3(skillsRoot, name, "SKILL.md");
      const source = readFileSync(path, "utf8");
      const [header, content] = source.slice(4).split(/\n---\n(.*)/s);
      return {
        id: name,
        name,
        path,
        content,
        description: header.match(/^description: (.+)$/m)?.[1] ?? name
      };
    });
    await ctx.skill.transform((editor) => {
      for (const skill of skills)
        if (!editor.get(skill.id))
          editor.add(skill);
    });
    const controller = new AbortController;
    const capture = new V2Capture;
    const run = async () => {
      for await (const event of ctx.event.subscribe({ signal: controller.signal, types: [...captureTypes] })) {
        if (event.location && event.location.directory !== ctx.location.directory)
          continue;
        try {
          capture.accept(event);
        } catch (error) {
          console.warn("Titan could not write an OpenCode trace", error);
        }
      }
    };
    const running = run().catch((error) => {
      if (!controller.signal.aborted)
        console.warn("Titan OpenCode capture stopped", error);
    });
    return () => {
      controller.abort();
      return running;
    };
  }
};
export {
  server_default as default
};
