# MCP Intelligence Agent — Setup Issues & Fixes

## Overview

This document explains the problems encountered when setting up the MCP Intelligence Agent locally on Windows, and exactly what was done to fix each one.

---

## Fix 1 — API Key Configuration

### What was the issue?
The app needed an API key to talk to an AI model (Grok-3 by xAI). There was no `.env` file set up with credentials.

### What was changed?
**File created:** `.env` (copied from `.env.example`)

Key settings added:
```
LLM_PROVIDER=xai
XAI_API_KEY=<your key>
XAI_MODEL=grok-3
```

---

## Fix 2 — Broken Python Packages (`tools_pack_impl` and `tools_pack_lib`)

### What was the issue?
The repository had two items that Python needed to treat as code packages:
- `tools-pack/tools_pack_impl`
- `tools-pack/tools_pack_lib`

But both were actually **plain text files** containing just a directory name (`impl` and `lib` respectively). Python tried to import them as code packages and failed with:

```
ModuleNotFoundError: No module named 'tools_pack_impl'
```

This meant SAJHA (the tool server) could not load any of the custom financial tools (file listing, PDF reading, database queries, etc.).

### What was the fix?
Both text files were deleted and replaced with proper Python package folders.

**Files created:**

`tools-pack/tools_pack_impl/__init__.py`
```python
import os
__path__ = [os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'impl'))]
```

`tools-pack/tools_pack_lib/__init__.py`
```python
import os
__path__ = [os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lib'))]
```

The `__path__` trick tells Python: "when anyone imports from `tools_pack_impl`, look inside the `impl/` folder instead." This is a standard Python technique called a namespace package redirect.

**Result:** SAJHA went from loading **0 tools** to loading **84 tools**.

---

## Fix 3 — Missing Python Dependencies

### What was the issue?
The custom tools needed several Python libraries to function (for reading PDFs, searching text, querying databases, etc.). These were not installed.

Running the tools caused errors like:
```
ModuleNotFoundError: No module named 'rank_bm25'
```

### What was the fix?
Installed the missing packages:
```bash
pip install -r requirements.txt
pip install -r tools-pack/requirements.txt
```

**Packages installed:**
- `rank-bm25` — full-text file search
- `pdfplumber` — reading PDF files
- `pymupdf` — PDF processing
- `python-docx` — reading Word documents
- `openpyxl` — reading Excel files
- `pandas` — data analysis
- `plotly` — chart generation
- `pyarrow` — Parquet file support
- `duckdb` — SQL on local files

---

## Fix 4 — Agent Started Before Tools Were Ready

### What was the issue?
The application has two servers that must start in order:
1. **SAJHA** (tool server) — must start first and load all tools
2. **Agent server** — connects to SAJHA and downloads the list of available tools

When the agent server started, SAJHA was still initialising and reported 0 tools available. The agent **memorised that empty list at startup** and used it for all future requests.

So when a user asked "list my files", Grok-3 would say "I'll list your files now" — but had no tool to actually do it.

The startup log confirmed this:
```
SAJHA returned only 0 tools on attempt 1 — retrying in 5s...
...
Discovered 0 additional SAJHA tools (attempt 6)
```

### What was the fix?
- Waited for SAJHA to fully load (84 tools registered)
- Restarted the agent server so it rediscovered the full tool list

After restart:
```
Discovered 79 additional SAJHA tools (attempt 1)
```

**File modified:** `agent/llm_factory.py` — also removed the `stream_options` parameter from the xAI config (see Fix 5).

---

## Fix 5 — xAI (Grok-3) Not Making Tool Calls

### What was the issue?
Even after the agent knew about the tools, Grok-3 was not actually calling them. It would generate text like "I'll list your files now" but never execute the tool.

Two sub-causes were found:

**Sub-cause A — `stream_options` parameter**
The xAI config had `stream_options={"include_usage": True}` which is an OpenAI-specific parameter. Passing it to xAI's API caused a warning and potentially disrupted tool call streaming.

**File modified:** `agent/llm_factory.py` (line 67)

Before:
```python
return ChatOpenAI(
    model=model,
    base_url='https://api.x.ai/v1',
    api_key=api_key,
    temperature=0,
    streaming=True,
    max_tokens=int(max_tok),
    stream_options={"include_usage": True},  # ← removed
)
```

After:
```python
return ChatOpenAI(
    model=model,
    base_url='https://api.x.ai/v1',
    api_key=api_key,
    temperature=0,
    streaming=True,
    max_tokens=int(max_tok),
)
```

---

## Fix 6 — Worker in Multi-Agent Mode

### What was the issue?
The worker `w-market-risk` was configured with `agent_mode: multi`. In multi-agent mode, every user request is handed to a **sub-agent** (a second copy of Grok-3) to handle.

The sub-agent would receive the task "list uploaded files" and instead of calling the tool, would respond with text like `"call list_uploaded_files"` — describing what it should do rather than doing it. This is a known limitation of Grok-3 in sub-agent orchestration contexts.

### What was the fix?
Switched the worker to single-agent mode via the admin API:

```
PUT /api/super/workers/w-market-risk
{ "agent_mode": "single" }
```

**File updated automatically by the API:**
`archive/sajhamcpserver-v2.9.8-fork/config/workers.json`

Changed: `"agent_mode": "multi"` → `"agent_mode": "single"`

In single-agent mode, Grok-3 handles requests directly and calls tools itself without delegating to a sub-agent.

---

## How to Start the Application

Run these two commands in separate terminals every time you want to use the app:

**Terminal 1 — Start SAJHA (tool server):**
```bash
cd mcp-intelligence-agent
PYTHONUTF8=1 SAJHA_CONFIG_TOOLS_DIR="$(pwd)/tools-pack/configs" PYTHONPATH="$(pwd)/tools-pack" python sajhamcpserver-upstream/run_server.py
```

**Terminal 2 — Start Agent (wait ~10 seconds after Terminal 1 shows "READY"):**
```bash
cd mcp-intelligence-agent
PYTHONUTF8=1 uvicorn agent_server:app --port 8000
```

**Then open:** http://localhost:8000/login.html

**Login:** `risk_agent` / `RiskAgent2025!`

> **Important:** Always start SAJHA first and wait for it to show "SAJHA MCP Server v3 READY" before starting the agent server. If you start them the wrong way round, restart the agent server.

---

## Summary Table

| # | Problem | Root Cause | Fix |
|---|---------|-----------|-----|
| 1 | No AI model connected | Missing `.env` file | Created `.env` with xAI API key |
| 2 | 0 tools loaded in SAJHA | `tools_pack_impl` and `tools_pack_lib` were text files, not Python packages | Replaced with proper Python package folders |
| 3 | Tools crashed on execution | Missing pip packages (`rank-bm25`, `pdfplumber`, etc.) | `pip install -r tools-pack/requirements.txt` |
| 4 | Agent had no tools to call | Agent server started before SAJHA finished loading | Restarted agent server after SAJHA was fully ready |
| 5 | Grok-3 didn't execute tools | `stream_options` parameter not supported by xAI | Removed from `llm_factory.py` |
| 6 | File listing returned empty | Worker in multi-agent mode; sub-agent described tools instead of calling them | Switched worker to single-agent mode |
