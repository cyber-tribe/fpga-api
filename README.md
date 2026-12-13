# CyberTribe FPGA Testbench API

A small public API that runs Icarus Verilog testbenches in the cloud and
returns the simulation output plus a waveform summary. Built so that AI
agents (and humans) can check Verilog designs without installing a local
toolchain. No sign-up, no API key.

- Service: Cloud Run, `fpga-testbench-api`, asia-northeast1
- Engine: Icarus Verilog (`iverilog` + `vvp`), run server-side; Icarus
  Verilog is GPL software — its source is available from the Icarus
  Verilog project (https://github.com/steveicarus/iverilog).

## Endpoints

| Method | Path | Description |
| --- | --- | --- |
| GET | `/` | Human-readable description |
| GET | `/healthz` | Liveness probe (`ok`) |
| GET | `/openapi.json` | OpenAPI 3.1 spec |
| POST | `/v1/run` | Compile and run a testbench |
| POST | `/mcp` | MCP endpoint (streamable HTTP), tool `run_testbench` |

### POST /v1/run

```bash
curl -X POST "$SERVICE_URL/v1/run" -H 'Content-Type: application/json' -d '{
  "design": "module counter(input clk, input rst, output reg [3:0] count); always @(posedge clk) begin if (rst) count <= 0; else count <= count + 1; end endmodule",
  "testbench": "module tb; reg clk = 0; reg rst = 1; wire [3:0] count; counter dut(.clk(clk), .rst(rst), .count(count)); always #5 clk = ~clk; initial begin $dumpfile(\"dump.vcd\"); $dumpvars(0, tb); #12 rst = 0; #100; $display(\"final count = %0d\", count); $finish; end endmodule"
}'
```

Response (`status` is `ok`, `compile_error`, `timeout` or `output_limit`):

```json
{
  "status": "ok",
  "stdout": "final count = 10\n",
  "compile_log": "",
  "waveform": {
    "signals": [
      {"name": "tb.clk", "width": 1, "transitions": 23,
       "first_change_ns": 5, "last_change_ns": 115, "final_value": "1"},
      {"name": "tb.count", "width": 4, "transitions": 10,
       "first_change_ns": 15, "last_change_ns": 105, "final_value": "1010"}
    ],
    "duration_ns": 115
  },
  "duration_ms": 240
}
```

The waveform summary appears when the testbench leaves a VCD file in its
working directory (e.g. via `$dumpfile("dump.vcd")`). Times are
normalized to nanoseconds using the VCD `$timescale`.

## Limits and safety

- Request body ≤ 160KB; `design` and `testbench` ≤ 64KB each (HTTP 413
  with a reason when exceeded).
- Compile ≤ 20s; simulation ≤ 10s wall clock, memory- and file-size
  capped per run; stdout returned ≤ 32KB (runs flooding past 8MB are
  stopped and reported as `output_limit`).
- Submitted code runs as an unprivileged user in a fresh temporary
  directory inside a short-lived sandbox container. Code and results are
  never stored; the temporary directory is deleted after each request.
- Cloud Run bounds: 512Mi / 1 CPU per instance, concurrency 4,
  max 2 instances, scale to zero. Worst case is a few hundred yen per
  month even under continuous load at the instance caps.

## Usage stats

The service emits one structured log line per discovery fetch
(`{"kind":"meta"}`) and per run (`{"kind":"run", ...}`), without any code
content. Count them with:

```bash
python3 stats.py            # per-day (JST) and total, last 30 days
```

## Deploy

```bash
export GOOGLE_APPLICATION_CREDENTIALS=$HOME/.config/gcp/key.json
gcloud run deploy fpga-testbench-api --source . \
  --region asia-northeast1 --project cyber-tribe-muse \
  --memory 512Mi --cpu 1 --concurrency 4 --max-instances 2 \
  --min-instances 0 --timeout 30s --allow-unauthenticated
```
