import { afterAll, beforeAll, expect, mock, test } from "bun:test"
import { mkdtempSync, readFileSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join, resolve } from "node:path"

const directory = mkdtempSync(join(tmpdir(), "titan-pi-redaction-"))
const previousHome = process.env.TITAN_HOME
const previousSpool = process.env.TITAN_SPOOL_DIR
const previousMode = process.env.TITAN_SECRET_MODE
const handlers = new Map<string, Array<(event: unknown) => Promise<void>>>()
const corpus = (JSON.parse(readFileSync(resolve(import.meta.dir, "../../tests/fixtures/synthetic-secret-corpus.json"), "utf8")) as string[][])
  .map(parts => parts.join(""))
const audit = Object.fromEntries(Object.entries(
  JSON.parse(readFileSync(resolve(import.meta.dir, "../../tests/fixtures/original-audit-synthetic.json"), "utf8")) as Record<string, string[]>
).map(([name, parts]) => [name, parts.join("")]))

beforeAll(async () => {
  process.env.TITAN_HOME = directory
  process.env.TITAN_SPOOL_DIR = join(directory, "traces")
  delete process.env.TITAN_SECRET_MODE
  mock.module("typebox", () => ({ Type: new Proxy({}, { get: () => () => ({}) }) }))
  const extension = (await import("./index")).default
  extension({
    on(name: string, handler: (event: unknown) => Promise<void>) {
      handlers.set(name, [...(handlers.get(name) || []), handler])
    },
    registerTool() {}, registerCommand() {},
  } as never)
})

afterAll(() => {
  for (const [name, value] of [["TITAN_HOME", previousHome], ["TITAN_SPOOL_DIR", previousSpool], ["TITAN_SECRET_MODE", previousMode]]) {
    if (value === undefined) delete process.env[name]
    else process.env[name] = value
  }
  rmSync(directory, { recursive: true, force: true })
})

test("Pi redacts every synthetic category before writing a spool", async () => {
  const userHandler = handlers.get("message_end")?.[0]
  expect(userHandler).toBeDefined()
  if (!userHandler) throw new Error("Pi did not register the message handler")
  for (const secret of [...corpus, ...Object.values(audit)]) await userHandler({ message: { role: "user", content: `Remember ${secret}` } })
  const content = readFileSync(join(directory, "traces", "default.jsonl"), "utf8")
  for (const secret of [...corpus, ...Object.values(audit)]) expect(content).not.toContain(secret)
  expect(content.trim().split("\n")).toHaveLength(60)
})

test("Pi strict mode writes only a blocked note", async () => {
  process.env.TITAN_SECRET_MODE = "strict"
  const userHandler = handlers.get("message_end")?.[0]
  if (!userHandler) throw new Error("Pi did not register the message handler")
  await userHandler({ message: { role: "user", content: `context ${corpus[13]}` } })
  const events = readFileSync(join(directory, "traces", "default.jsonl"), "utf8").trim().split("\n").map(line => JSON.parse(line))
  expect(events.at(-1).event_type).toBe("credential_blocked")
  expect(events.at(-1).payload).toEqual({ blocked: true })
})


test("Pi redacts short structured keys before serializing tool arguments", async () => {
  delete process.env.TITAN_SECRET_MODE
  const toolHandler = handlers.get("tool_result")?.[0]
  if (!toolHandler) throw new Error("Pi did not register the tool handler")
  await toolHandler({ toolName: "example", input: { key: "short-fixture" }, isError: false, content: "done" })
  const content = readFileSync(join(directory, "traces", "default.jsonl"), "utf8")
  expect(content).not.toContain("short-fixture")
  expect(content).toContain("[REDACTED]")
})
