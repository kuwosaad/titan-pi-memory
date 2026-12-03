import { expect, mock, test } from "bun:test";
import { mkdtempSync, readFileSync, rmSync, statSync, symlinkSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createServer } from "node:http";
import { once } from "node:events";

mock.module("typebox", () => ({ Type: new Proxy({}, { get: () => () => ({}) }) }));

test("Pi startup creates private data and refuses a linked trace", async () => {
  const root = mkdtempSync(join(tmpdir(), "titan-pi-permissions-"));
  const home = join(root, "agent");
  const oldHome = process.env.TITAN_HOME;
  const oldSpool = process.env.TITAN_SPOOL_DIR;
  const oldApi = process.env.TITAN_PI_API_URL;
  process.env.TITAN_HOME = home;
  process.env.TITAN_SPOOL_DIR = join(home, "traces");
  const server = createServer((_request, response) => {
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ agent_name: "pi", titan_home: home, http_auth: "token-v1" }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("Expected a loopback port");
  process.env.TITAN_PI_API_URL = `http://127.0.0.1:${address.port}`;
  const handlers = new Map<string, Array<(...args: any[]) => Promise<void>>>();
  const pi = {
    on(name: string, handler: (...args: any[]) => Promise<void>) {
      handlers.set(name, [...(handlers.get(name) || []), handler]);
    },
    registerTool() {}, registerCommand() {},
  };
  const oldUmask = process.umask(0);
  try {
    const { default: extension } = await import("../tools/pi_extension/index.ts");
    extension(pi as never);
    await handlers.get("session_start")![0]({}, {
      sessionManager: { getSessionId: () => "session" },
      ui: { setStatus() {}, notify() {} },
    });
    expect(statSync(home).mode & 0o777).toBe(0o700);
    expect(statSync(join(home, "config")).mode & 0o777).toBe(0o700);
    expect(statSync(join(home, ".env")).mode & 0o777).toBe(0o600);
    expect(statSync(join(home, "config", "embedding_models.yaml")).mode & 0o777).toBe(0o600);
    expect(statSync(join(home, "traces", "session.jsonl")).mode & 0o777).toBe(0o600);
    const outside = join(root, "outside");
    writeFileSync(outside, "untouched");
    const trace = join(home, "traces", "session.jsonl");
    unlinkSync(trace);
    symlinkSync(outside, trace);
    await expect(handlers.get("message_end")![0]({ message: { role: "user", content: "private" } })).rejects.toThrow();
    expect(readFileSync(outside, "utf8")).toBe("untouched");
  } finally {
    process.umask(oldUmask);
    await new Promise<void>((resolve) => server.close(() => resolve()));
    if (oldApi === undefined) delete process.env.TITAN_PI_API_URL; else process.env.TITAN_PI_API_URL = oldApi;
    if (oldHome === undefined) delete process.env.TITAN_HOME; else process.env.TITAN_HOME = oldHome;
    if (oldSpool === undefined) delete process.env.TITAN_SPOOL_DIR; else process.env.TITAN_SPOOL_DIR = oldSpool;
    rmSync(root, { recursive: true, force: true });
  }
});
