import { expect, test } from "bun:test"
import { chmodSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, statSync, symlinkSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { writeBatch } from "../src/capture"

test("OpenCode capture secures its files and does not follow a spool link", () => {
  const root = mkdtempSync(join(tmpdir(), "titan-opencode-permissions-"))
  const home = join(root, "agent")
  const spool = join(home, "traces")
  const oldHome = process.env.TITAN_HOME
  const oldSpool = process.env.TITAN_SPOOL_DIR
  const oldAgent = process.env.TITAN_AGENT_NAME
  const oldUmask = process.umask(0)
  try {
    mkdirSync(home)
    chmodSync(home, 0o755)
    process.env.TITAN_HOME = home
    process.env.TITAN_SPOOL_DIR = spool
    process.env.TITAN_AGENT_NAME = "opencode"
    writeBatch("session", [{ event_type: "user_message" }])
    expect(statSync(home).mode & 0o777).toBe(0o700)
    expect(statSync(spool).mode & 0o777).toBe(0o700)
    expect(statSync(join(spool, readdirSync(spool)[0])).mode & 0o777).toBe(0o600)
    const outside = join(root, "outside")
    mkdirSync(outside)
    writeFileSync(join(outside, "untouched"), "safe")
    const link = join(root, "linked-spool")
    symlinkSync(outside, link)
    process.env.TITAN_SPOOL_DIR = link
    expect(() => writeBatch("session", [{ event_type: "user_message" }])).toThrow()
    expect(readFileSync(join(outside, "untouched"), "utf8")).toBe("safe")
  } finally {
    process.umask(oldUmask)
    if (oldHome === undefined) delete process.env.TITAN_HOME; else process.env.TITAN_HOME = oldHome
    if (oldSpool === undefined) delete process.env.TITAN_SPOOL_DIR; else process.env.TITAN_SPOOL_DIR = oldSpool
    if (oldAgent === undefined) delete process.env.TITAN_AGENT_NAME; else process.env.TITAN_AGENT_NAME = oldAgent
  }
})
