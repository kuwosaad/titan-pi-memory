import { expect, test } from "bun:test"
import { mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { eventBase, writeBatch } from "../src/capture"
import { resolve } from "node:path"
import { cleanText, cleanValue, redact } from "../src/secret_detector"

const corpus = (JSON.parse(readFileSync(resolve(import.meta.dir, "../../../tests/fixtures/synthetic-secret-corpus.json"), "utf8")) as string[][])
  .map(parts => parts.join(""))
const audit = Object.fromEntries(Object.entries(
  JSON.parse(readFileSync(resolve(import.meta.dir, "../../../tests/fixtures/original-audit-synthetic.json"), "utf8")) as Record<string, string[]>
).map(([name, parts]) => [name, parts.join("")]))

test("the generated detector removes all synthetic audit categories", () => {
  expect(corpus).toHaveLength(30)
  for (const value of corpus) {
    const result = cleanText(value)
    expect(result.count).toBeGreaterThan(0)
    expect(result.text).not.toContain(value)
  }
})

test("strict mode drops the payload when it contains a credential", () => {
  const previous = process.env.TITAN_SECRET_MODE
  process.env.TITAN_SECRET_MODE = "strict"
  try {
    expect(redact({ content: `private ${corpus[13]}` })).toBe("[credential blocked]")
  } finally {
    if (previous === undefined) delete process.env.TITAN_SECRET_MODE
    else process.env.TITAN_SECRET_MODE = previous
  }
})

test("ordinary paths, UUIDs, prose, and commit hashes remain intact", () => {
  for (const value of ["/tmp/claude/fixture-session.jsonl", "550e8400-e29b-41d4-a716-446655440000", "Please send the report tomorrow.", "commit a1b2c3d4e5f60718293a4b5c6d7e8f90"]) {
    expect(cleanText(value).text).toBe(value)
  }
})


test("the benign corpus has no redactions", () => {
  const benign: string[] = JSON.parse(readFileSync(resolve(import.meta.dir, "../../../tests/fixtures/secret-detector-benign.json"), "utf8"))
  expect(benign.length).toBeGreaterThanOrEqual(55)
  for (const value of benign) expect(cleanText(value).text).toBe(value)
})


test("OpenCode writes sanitized events and strict blocked notes", () => {
  const directory = mkdtempSync(join(tmpdir(), "titan-opencode-redaction-"))
  const saved = { home: process.env.TITAN_HOME, spool: process.env.TITAN_SPOOL_DIR, agent: process.env.TITAN_AGENT_NAME, mode: process.env.TITAN_SECRET_MODE }
  process.env.TITAN_HOME = directory
  process.env.TITAN_SPOOL_DIR = directory
  process.env.TITAN_AGENT_NAME = "opencode"
  delete process.env.TITAN_SECRET_MODE
  try {
    writeBatch("session", [...corpus, ...Object.values(audit)].map((value, index) => eventBase("session", `event-${index}`, "user_message", { content: `Remember ${value}` })))
    process.env.TITAN_SECRET_MODE = "strict"
    writeBatch("session", [eventBase("session", "blocked", "user_message", { content: `Remember ${corpus[13]}` })])
    const content = readdirSync(directory).filter(name => name.endsWith(".jsonl")).map(name => readFileSync(join(directory, name), "utf8")).join("")
    for (const value of [...corpus, ...Object.values(audit)]) expect(content).not.toContain(value)
    const events = content.trim().split("\n").map(line => JSON.parse(line))
    expect(events).toHaveLength(61)
    expect(events.some(event => event.event_type === "credential_blocked" && event.payload.blocked === true)).toBe(true)
  } finally {
    for (const [key, value] of Object.entries({ TITAN_HOME: saved.home, TITAN_SPOOL_DIR: saved.spool, TITAN_AGENT_NAME: saved.agent, TITAN_SECRET_MODE: saved.mode })) {
      if (value === undefined) delete process.env[key]
      else process.env[key] = value
    }
    rmSync(directory, { recursive: true, force: true })
  }
})


test("the generated detector catches the original synthetic audit samples", () => {
  expect(Object.keys(audit)).toHaveLength(30)
  for (const value of Object.values(audit)) {
    const result = cleanText(value)
    expect(result.count).toBeGreaterThan(0)
    expect(result.text).not.toContain(value)
  }
})


test("ordinary token usage metrics do not trigger strict blocking", () => {
  expect(cleanValue({ usage: { input_tokens: 100, output_tokens: 20, token_count: 120 } }).count).toBe(0)
  expect(cleanValue({ access_token: "short-value" }).count).toBe(1)
})


test("benign structured keys are kept and extra credential shapes are caught", () => {
  expect(cleanValue({ author: "docs team", oauth_state: "pending", tokens_used: 512, max_tokens: 4096 }).count).toBe(0)
  for (const key of ["auth", "auth_token", "authorization", "x-auth-header"]) expect(cleanValue({ [key]: "value" }).count).toBe(1)
  for (const text of ["redis://:pw12345@cache:6379/0", "postgresql://:hunter2@db/app",
    "-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQOYBF\n-----END PGP PRIVATE KEY BLOCK-----",
    "pasted -----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA", "café_password=x9y8z7", "DB_PASSWORD=hunter",
    "password: hunter2", "Authorization: Basic dXNlcjpwYXNz"]) expect(cleanText(text).count).toBeGreaterThan(0)
  expect(cleanText("café_password=x9y8z7").text).toBe("café_password=[REDACTED]")
})
