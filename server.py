#!/usr/bin/env python3
"""CyberTribe FPGA Testbench API.

Runs Icarus Verilog testbenches submitted over HTTP and returns the
simulation output plus a waveform summary parsed from the VCD dump.
Submitted code is executed in a fresh temporary directory and is never
stored: the directory is deleted as soon as the request finishes.

Endpoints:
  GET  /            human-readable description
  GET  /healthz     liveness probe
  GET  /openapi.json  OpenAPI 3 spec for POST /v1/run
  POST /v1/run      run a testbench (JSON: design, testbench, top?)
  POST /mcp         minimal streamable-HTTP MCP endpoint (tool: run_testbench)
"""

import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- limits
MAX_BODY_BYTES = 160 * 1024          # whole JSON request body
MAX_SOURCE_BYTES = 64 * 1024         # design / testbench each
COMPILE_LOG_CAP = 8 * 1024
STDOUT_CAP = 32 * 1024               # bytes of stdout returned to caller
STDOUT_KILL_BYTES = 8 * 1024 * 1024  # kill vvp if it floods past this
VCD_READ_CAP = 5 * 1024 * 1024
COMPILE_TIMEOUT_S = 20.0
RUN_TIMEOUT_S = 10.0
VVP_MEM_BYTES = 320 * 1024 * 1024    # RLIMIT_AS for the simulator process
VVP_FILE_BYTES = 32 * 1024 * 1024    # RLIMIT_FSIZE (caps VCD growth)
MAX_CONCURRENT_RUNS = 2

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "openapi.json"), encoding="utf-8") as fh:
    OPENAPI_TEMPLATE = fh.read()

_run_slots = threading.BoundedSemaphore(MAX_CONCURRENT_RUNS)


def log_event(obj):
    """One structured JSON log line on stdout (parsed by Cloud Logging)."""
    try:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


# ---------------------------------------------------------------- VCD parsing
_UNIT_TO_NS = {"s": 1e9, "ms": 1e6, "us": 1e3, "ns": 1.0, "ps": 1e-3, "fs": 1e-6}


def _timescale_factor_ns(text):
    m = re.search(r"(\d+)\s*(fs|ps|ns|us|ms|s)\b", text)
    if not m:
        return 1.0
    return int(m.group(1)) * _UNIT_TO_NS[m.group(2)]


def parse_vcd(path):
    """Summarize a VCD file: per-signal transitions and final values."""
    with open(path, "rb") as fh:
        raw = fh.read(VCD_READ_CAP)
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()

    factor = 1.0
    signals = {}  # id -> dict(name, width, transitions, first, last, final)
    scope = []
    in_defs = True
    in_dumpvars = False
    cur_time = 0.0
    duration = 0.0

    for line in lines:
        s = line.strip()
        if in_defs:
            if s.startswith("$timescale"):
                # may span until $end on the same line
                factor = _timescale_factor_ns(s)
            elif s.startswith("$scope"):
                parts = s.split()
                if len(parts) >= 3:
                    scope.append(parts[2])
            elif s.startswith("$upscope"):
                if scope:
                    scope.pop()
            elif s.startswith("$var"):
                parts = s.split()
                # $var <type> <width> <id> <name> [range] $end
                if len(parts) >= 5:
                    try:
                        width = int(parts[2])
                    except ValueError:
                        width = 1
                    vid = parts[3]
                    name = parts[4]
                    full = ".".join(scope + [name]) if scope else name
                    signals[vid] = {
                        "name": full,
                        "width": width,
                        "transitions": 0,
                        "first_change_ns": None,
                        "last_change_ns": None,
                        "final_value": None,
                    }
            elif s.startswith("$enddefinitions"):
                in_defs = False
            continue

        if s.startswith("#"):
            try:
                cur_time = int(s[1:].split()[0]) * factor
            except (ValueError, IndexError):
                continue
            duration = max(duration, cur_time)
        elif s.startswith("$dumpvars"):
            in_dumpvars = True
        elif s.startswith("$end") and in_dumpvars:
            in_dumpvars = False
        elif s.startswith("$"):
            continue
        elif s:
            # value change: scalar "0<id>" / "1<id>" / "x<id>", or "b<bits> <id>"
            if s[0] in "01xXzZ":
                value, vid = s[0].lower(), s[1:].strip()
            elif s[0] in "bB":
                parts = s.split()
                if len(parts) != 2:
                    continue
                value, vid = parts[0][1:].lower(), parts[1]
            elif s[0] in "rR":
                parts = s.split()
                if len(parts) != 2:
                    continue
                value, vid = parts[0][1:], parts[1]
            else:
                continue
            sig = signals.get(vid)
            if sig is None:
                continue
            sig["final_value"] = value
            if not in_dumpvars:
                sig["transitions"] += 1
                if sig["first_change_ns"] is None:
                    sig["first_change_ns"] = cur_time
                sig["last_change_ns"] = cur_time

    def clean_ns(v):
        if v is None:
            return None
        return int(v) if float(v).is_integer() else round(v, 3)

    return {
        "signals": [
            {
                "name": sig["name"],
                "width": sig["width"],
                "transitions": sig["transitions"],
                "first_change_ns": clean_ns(sig["first_change_ns"]),
                "last_change_ns": clean_ns(sig["last_change_ns"]),
                "final_value": sig["final_value"],
            }
            for sig in signals.values()
        ],
        "duration_ns": clean_ns(duration),
    }


# ---------------------------------------------------------------- runner
class InputTooLarge(Exception):
    pass


def _check_sizes(design, testbench):
    if len(design.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise InputTooLarge("design source exceeds 64KB")
    if len(testbench.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise InputTooLarge("testbench source exceeds 64KB")


def _limits():
    resource.setrlimit(resource.RLIMIT_AS, (VVP_MEM_BYTES, VVP_MEM_BYTES))
    resource.setrlimit(resource.RLIMIT_FSIZE, (VVP_FILE_BYTES, VVP_FILE_BYTES))
    cpu = int(RUN_TIMEOUT_S) + 5
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))


def _compile(tmp, top, testbench_src):
    """Try iverilog invocations until one succeeds. Returns (ok, log)."""
    attempts = []
    if top:
        attempts.append(["-s", top])
    attempts.append([])
    if re.search(r"(?m)^\s*module\s+tb\b", testbench_src):
        attempts.append(["-s", "tb"])
    seen = set()
    last_log = ""
    for extra in attempts:
        key = tuple(extra)
        if key in seen:
            continue
        seen.add(key)
        cmd = (
            ["iverilog", "-g2012"]
            + list(extra)
            + ["-o", "sim.vvp", "design.v", "tb.v"]
        )
        try:
            proc = subprocess.run(
                cmd,
                cwd=tmp,
                capture_output=True,
                timeout=COMPILE_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return False, "iverilog timed out"
        out = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
        if proc.returncode == 0:
            return True, out
        last_log = out
    return False, last_log


def _run_vvp(tmp):
    """Run vvp with wall-clock timeout and stdout draining.

    Returns (status, stdout_bytes, truncated, flooded).
    """
    # stdbuf -oL: vvp block-buffers stdout when piped; line buffering keeps
    # partial output available when a run is killed on timeout.
    if shutil.which("stdbuf"):
        cmd = ["stdbuf", "-oL", "-eL", "vvp", "sim.vvp"]
    else:
        cmd = ["vvp", "sim.vvp"]
    proc = subprocess.Popen(
        cmd,
        cwd=tmp,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        preexec_fn=_limits,
        start_new_session=True,
    )
    kept = bytearray()
    state = {"total": 0, "flooded": False}

    def kill_tree():
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def drain():
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                break
            state["total"] += len(chunk)
            if len(kept) < STDOUT_CAP:
                kept.extend(chunk[: STDOUT_CAP - len(kept)])
            if state["total"] > STDOUT_KILL_BYTES and not state["flooded"]:
                state["flooded"] = True
                kill_tree()

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=RUN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree()
        proc.wait()
    reader.join(timeout=5)
    truncated = state["total"] > STDOUT_CAP
    return timed_out, bytes(kept), truncated, state["flooded"]


def run_testbench(design, testbench, top=None):
    """Execute one testbench. Returns the API result dict."""
    _check_sizes(design, testbench)
    started = time.time()
    tmp = tempfile.mkdtemp(prefix="fpga-run-")
    try:
        with open(os.path.join(tmp, "design.v"), "w", encoding="utf-8") as fh:
            fh.write(design)
        with open(os.path.join(tmp, "tb.v"), "w", encoding="utf-8") as fh:
            fh.write(testbench)

        ok, clog = _compile(tmp, top, testbench)
        duration_ms = int((time.time() - started) * 1000)
        if not ok:
            return {
                "status": "compile_error",
                "stdout": "",
                "compile_log": clog[:COMPILE_LOG_CAP],
                "waveform": None,
                "duration_ms": duration_ms,
            }

        with _run_slots:
            timed_out, out_bytes, truncated, flooded = _run_vvp(tmp)
        duration_ms = int((time.time() - started) * 1000)
        stdout = out_bytes.decode("utf-8", errors="replace")

        waveform = None
        vcd_path = None
        for name in sorted(os.listdir(tmp)):
            if name.endswith(".vcd"):
                vcd_path = os.path.join(tmp, name)
                break
        if vcd_path is not None:
            try:
                waveform = parse_vcd(vcd_path)
            except Exception:
                waveform = None

        if timed_out:
            status = "timeout"
        elif flooded:
            status = "output_limit"
        else:
            status = "ok"
        result = {
            "status": status,
            "stdout": stdout,
            "compile_log": "",
            "waveform": waveform,
            "duration_ms": duration_ms,
        }
        if truncated:
            result["stdout_truncated"] = True
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- HTTP layer
INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>CyberTribe FPGA Testbench API</title></head>
<body>
<h1>CyberTribe FPGA Testbench API</h1>
<p>Run Icarus Verilog testbenches in the cloud and get back the simulation
output plus a waveform summary. No sign-up, no API key.</p>
<ul>
<li><code>POST /v1/run</code> &mdash; JSON body:
<code>{"design": "&lt;verilog&gt;", "testbench": "&lt;verilog testbench&gt;", "top": "&lt;optional top module&gt;"}</code></li>
<li><code>GET /openapi.json</code> &mdash; <a href="/openapi.json">OpenAPI spec</a></li>
<li><code>POST /mcp</code> &mdash; MCP endpoint, tool name <code>run_testbench</code></li>
</ul>
<p>Limits: design and testbench up to 64KB each, 10 seconds of simulation
wall-clock time, stdout capped at 32KB. If the testbench writes a VCD file
(e.g. <code>$dumpfile("dump.vcd")</code>), a per-signal summary is returned.
Submitted code is executed in a throwaway sandbox and is never stored.</p>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # -- helpers
    def _send(self, code, body, content_type="application/json"):
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):  # silence default access log
        pass

    # -- GET
    def do_GET(self):
        if self.path == "/healthz":
            self._send(200, "ok", "text/plain; charset=utf-8")
        elif self.path == "/":
            log_event({"kind": "meta", "path": "/"})
            self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        elif self.path == "/openapi.json":
            log_event({"kind": "meta", "path": "/openapi.json"})
            proto = self.headers.get("X-Forwarded-Proto", "https")
            host = self.headers.get("Host", "")
            spec = OPENAPI_TEMPLATE.replace(
                "__SERVICE_URL__", f"{proto}://{host}" if host else "/"
            )
            self._send(200, spec, "application/json")
        elif self.path == "/mcp":
            self._send(405, {"error": "use POST"})
        else:
            self._send(404, {"error": "not found"})

    # -- POST
    def do_POST(self):
        if self.path == "/v1/run":
            self._handle_run()
        elif self.path == "/mcp":
            self._handle_mcp()
        else:
            self._send(404, {"error": "not found"})

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            # drain a bounded amount so the connection stays sane
            self.rfile.read(min(length, MAX_BODY_BYTES + 1))
            raise InputTooLarge(
                f"request body exceeds {MAX_BODY_BYTES // 1024}KB"
            )
        return self.rfile.read(length) if length else b""

    def _handle_run(self):
        started = time.time()
        try:
            raw = self._read_body()
        except InputTooLarge as exc:
            self._send(413, {"error": str(exc)})
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(400, {"error": "request body must be JSON"})
            return
        design = payload.get("design")
        testbench = payload.get("testbench")
        top = payload.get("top")
        if not isinstance(design, str) or not isinstance(testbench, str):
            self._send(
                400, {"error": "'design' and 'testbench' must be strings"}
            )
            return
        if top is not None and not isinstance(top, str):
            self._send(400, {"error": "'top' must be a string"})
            return
        try:
            result = run_testbench(design, testbench, top)
        except InputTooLarge as exc:
            self._send(413, {"error": str(exc)})
            return
        except Exception as exc:  # never leak a stack trace to callers
            result = {
                "status": "error",
                "stdout": "",
                "compile_log": "",
                "waveform": None,
                "duration_ms": int((time.time() - started) * 1000),
                "error": f"internal error: {type(exc).__name__}",
            }
        log_event(
            {
                "kind": "run",
                "status": result.get("status"),
                "duration_ms": result.get("duration_ms"),
                "via": "rest",
            }
        )
        self._send(200, result)

    # -- MCP (minimal streamable HTTP, JSON-RPC 2.0)
    def _handle_mcp(self):
        try:
            raw = self._read_body()
        except InputTooLarge as exc:
            self._send(413, {"error": str(exc)})
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(
                400,
                {"jsonrpc": "2.0", "id": None,
                 "error": {"code": -32700, "message": "parse error"}},
            )
            return
        if isinstance(payload, list):
            responses = []
            for item in payload:
                resp = self._mcp_one(item)
                if resp is not None:
                    responses.append(resp)
            if not responses:
                self._send(202, b"", "text/plain")
            else:
                self._send(200, responses)
            return
        resp = self._mcp_one(payload)
        if resp is None:
            self._send(202, b"", "text/plain")
        else:
            self._send(200, resp)

    def _mcp_one(self, req):
        if not isinstance(req, dict):
            return None
        method = req.get("method")
        rid = req.get("id")
        params = req.get("params") or {}
        if rid is None:
            return None  # notification: nothing to answer
        if method == "initialize":
            version = params.get("protocolVersion") or "2025-03-26"
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "cybertribe-fpga-testbench",
                        "version": "1.0.0",
                    },
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"tools": [MCP_TOOL]},
            }
        if method == "tools/call":
            return self._mcp_call(rid, params)
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }

    def _mcp_call(self, rid, params):
        if params.get("name") != "run_testbench":
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32602, "message": "unknown tool"},
            }
        args = params.get("arguments") or {}
        design = args.get("design")
        testbench = args.get("testbench")
        top = args.get("top")
        if not isinstance(design, str) or not isinstance(testbench, str):
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": "'design' and 'testbench' are required strings"}
                            ),
                        }
                    ],
                    "isError": True,
                },
            }
        try:
            result = run_testbench(design, testbench, top)
        except InputTooLarge as exc:
            result = {"status": "input_too_large", "error": str(exc)}
            log_event({"kind": "run", "status": "input_too_large",
                       "duration_ms": 0, "via": "mcp"})
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result)}],
                    "isError": True,
                },
            }
        log_event(
            {
                "kind": "run",
                "status": result.get("status"),
                "duration_ms": result.get("duration_ms"),
                "via": "mcp",
            }
        )
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "content": [{"type": "text", "text": json.dumps(result)}],
                "isError": False,
            },
        }


MCP_TOOL = {
    "name": "run_testbench",
    "description": (
        "Compile and run a Verilog design with an Icarus Verilog testbench. "
        "Returns the simulation stdout and, when the testbench writes a VCD "
        "file ($dumpfile), a per-signal waveform summary. Limits: 64KB per "
        "source, 10s wall clock, 32KB stdout. Submitted code is never stored."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "design": {"type": "string", "description": "Verilog design source"},
            "testbench": {
                "type": "string",
                "description": "Verilog testbench source (top module)",
            },
            "top": {
                "type": "string",
                "description": "Optional top module name of the testbench",
            },
        },
        "required": ["design", "testbench"],
    },
}


def main():
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print(f"listening on {port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
