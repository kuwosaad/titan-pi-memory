"""Exercise Titan's save and recall through the Ollama HTTP protocol."""

import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from collections import Counter
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

MEMORY = "Always run the focused tests before merging a patch."
QUERY = "Which tests should I run before merging?"
ROOT = Path(__file__).resolve().parents[1]


class OllamaFixture(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, body))
        if self.path == "/api/chat":
            response = {"message": {"content": json.dumps({"memories": [MEMORY]})}}
        elif self.path == "/api/embed":
            response = {"embeddings": [[1.0, 0.3] for _ in body["input"]]}
        else:
            self.send_error(404)
            return
        payload = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def exercise_local_mode(home):
    with HTTPServer(("127.0.0.1", 0), OllamaFixture) as server:
        server.calls = []
        allowed = server.server_address
        blocked = []

        def restrict_network(event, args):
            if event in {"socket.connect", "socket.sendto", "socket.sendmsg"}:
                sock, address = args
                if sock.family not in {socket.AF_INET, socket.AF_INET6} or address is None:
                    return
                if address[:2] == allowed:
                    return
            elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
                try:
                    if ipaddress.ip_address(args[0]).is_loopback:
                        return
                except ValueError:
                    pass
            else:
                return
            blocked.append(event)
            raise PermissionError("The local-mode fixture blocked an unexpected network request")

        sys.addaudithook(restrict_network)
        for kind in ("EXTRACTION", "EMBEDDING"):
            config = home / f"{kind.lower()}.json"
            config.write_text(json.dumps({
                "current": "ollama",
                "ollama": {
                    "model": "fixture-model",
                    "base_url": f"http://{allowed[0]}:{allowed[1]}",
                    "dimensions": 2,
                },
            }), encoding="utf-8")
            os.environ[f"TITAN_{kind}_CONFIG_PATH"] = str(config)

        from app.storage.models import TracePacketRequest
        from app.save_pipeline.pipeline import handle_trace_packet, retrieve_memory_brief

        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            saved = handle_trace_packet(TracePacketRequest(
                session_id="local-network",
                goal=MEMORY,
                outcome="The focused tests passed before the patch was merged.",
                save_intent=True,
            ))
            assert saved["stored"], saved
            recalled = retrieve_memory_brief(QUERY, mode="both")
            assert any(MEMORY in item["text"] for item in recalled["memories"]), recalled
        finally:
            server.shutdown()
            server_thread.join()

        assert blocked == [], blocked
        assert any(path == "/api/chat" and MEMORY in json.dumps(body["messages"])
                   for path, body in server.calls)
        embed_inputs = [text for path, body in server.calls if path == "/api/embed"
                        for text in body["input"]]
        assert MEMORY in embed_inputs
        assert QUERY in embed_inputs
        print(json.dumps({
            "ollama_requests": Counter(path for path, _ in server.calls),
            "fixture_port": allowed[1],
            "blocked_requests": len(blocked),
        }))


def test_ollama_local_mode_has_no_outbound_connections(tmp_path):
    command = [sys.executable, "-m", "tests.test_ollama_local_network", str(tmp_path)]
    trace = os.getenv("TITAN_TEST_LOCAL_NETWORK_TRACE")
    if trace:
        # -f observes child processes that would bypass the Python audit hook.
        command = [
            "strace", "-f", "-s", "0", "-e", "trace=connect,sendto,sendmsg,sendmmsg",
            "-o", trace, *command,
        ]
    env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
        if key in os.environ
    }
    env.update({
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "TITAN_HOME": str(tmp_path),
        "TITAN_AGENT_NAME": "local-network",
        "TITAN_DEDUP_ENABLED": "false",
        # macOS requests can read proxy settings even without proxy env vars.
        "NO_PROXY": "127.0.0.1",
    })
    run = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr
    report = json.loads(run.stdout.splitlines()[-1])
    if trace:
        internet_calls = [
            line for line in Path(trace).read_text(encoding="utf-8").splitlines()
            if re.search(r"sa_family=AF_INET6?\b", line)
        ]
        internet_connects = [line for line in internet_calls if "connect(" in line]
        assert len(internet_connects) >= 3, internet_calls
        port = report["fixture_port"]
        assert all(
            f"sin_port=htons({port})" in line and 'inet_addr("127.0.0.1")' in line
            for line in internet_calls
        ), internet_calls
        report["traced_internet_connects"] = len(internet_connects)
        report["traced_non_loopback_connects"] = 0
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    exercise_local_mode(Path(sys.argv[1]))
