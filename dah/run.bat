@echo off
rem DAH one-click entry: run from this directory with local Python if present.
rem
rem   run.bat <dah command>      e.g. run.bat demo --cleanroom / run.bat think "..." / run.bat design "SaaS dashboard dark"
rem   run.bat gateway [--no-web]  v0.4.1: OpenAI-compatible model endpoint (127.0.0.1:8092); --no-web = local RAG only
rem   run.bat install-model      install the DAH provider into the DSH desktop profile (restart DSH to see it)
rem   run.bat accept [--full]    v0.3 real acceptance (pytest + MCP handshake + new features + live sidecar + benches)
rem   run.bat install-mcp        install DAH as an MCP server into the DSH desktop profile
rem   run.bat serve              run as an MCP stdio server (spawned by DSH / MCP clients)
rem   run.bat serve-http         v1.3: local HTTP dispatch service for the DSH web provider
rem                                (127.0.0.1:8093; GET /health + POST /dispatch; x-dah-token)
rem                                flags: --port N --quiet --print-token --stop
rem   run.bat dah on|off|status  v1.1: toggle DAH pinned (on = +399 tokens/request, off = 0; next request)
rem
rem NOTE: keep this file pure ASCII. cmd.exe parses it with the OEM/ANSI codepage, so a
rem UTF-8 Chinese comment can swallow the following newline and silently merge the next
rem command into the rem line (this actually broke the dah dispatch once - 2026-11-21).
setlocal
cd /d "%~dp0"
set "PY=%DAH_PYTHON%"
if not defined PY set "PY=python"

if /i "%~1"=="install-mcp" (
  "%PY%" scripts\install_mcp.py --install %2 %3 %4 %5 %6
  exit /b %errorlevel%
)
if /i "%~1"=="install-model" (
  "%PY%" scripts\install_model.py %2 %3 %4 %5 %6
  exit /b %errorlevel%
)
if /i "%~1"=="serve" (
  "%PY%" -m dah.mcp_server
  exit /b %errorlevel%
)
rem v1.3: HTTP dispatch service (dah/serve.py) for the DSH web provider plugin.
rem NOTE: "serve" above is the MCP stdio server and must stay (README + install_mcp rely on it),
rem so the new HTTP service gets its own name; both are one-liners over a python -m module.
if /i "%~1"=="serve-http" (
  "%PY%" -m dah.serve %2 %3 %4 %5 %6 %7 %8 %9
  exit /b %errorlevel%
)
rem v1.1: pinned switch. On/off takes effect on the next request (no DSH restart needed).
if /i "%~1"=="dah" (
  "%PY%" scripts\dah_switch.py %2 %3 %4 %5
  exit /b %errorlevel%
)
"%PY%" -m dah %*
