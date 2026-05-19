# MCP Intelligence Agent — Precise Technical Reference

Every answer includes the exact file path and line number for each fact stated.

---

## Q1. Where do I assign character count for tool response?

### Global default cap
**File:** `agent/tools.py` **line 142**
```python
_MAX_TOOL_OUTPUT_CHARS = 400_000  # ~100k tokens per tool
```
This is the ceiling applied to every tool response. The enforcement happens inside `_truncate_result()`.

### Where truncation is enforced
**File:** `agent/tools.py` **lines 175–216** — function `_truncate_result(result, tool_name)`

At **line 206–215**, for normal (non-chart) tools:
```python
limit = _TOOL_OUTPUT_LIMITS.get(tool_name, _MAX_TOOL_OUTPUT_CHARS)
serialised = json.dumps(result)
if len(serialised) <= limit:
    return result
truncated = serialised[:limit]
return {
    '_truncated': True,
    '_tool': tool_name,
    '_note': f'Output truncated from {len(serialised):,} to {limit:,} chars...',
    'data': truncated,
}
```
The serialised JSON string is sliced at `limit` chars. The original `result` is discarded and a truncation envelope is returned to the LLM instead.

### Per-tool overrides
**File:** `agent/tools.py` **lines 145–149**
```python
_TOOL_OUTPUT_LIMITS: dict = {
    'file_read':       400_000,
    'msdoc_read_word': 400_000,
    'pdf_read':        400_000,
}
```
Add any tool by its exact registered name to give it a custom ceiling. `_truncate_result()` checks this dict first at line 206 with `.get(tool_name, _MAX_TOOL_OUTPUT_CHARS)`.

### Chart/visualisation tools (separate path)
**File:** `agent/tools.py` **lines 171–204**

The set `_HTML_OUTPUT_TOOLS` at **line 171** contains `generate_chart`, `python_execute`, `python_run_script`, `create_report`, `render_document`, `create_dashboard`. For these tools, the `html` key is stripped and `_chart_ready: True` is injected at **line 189** instead of truncating the text. This prevents multi-MB HTML strings from entering the LLM context at all.

### Per-tool HTTP timeouts (related)
**File:** `agent/tools.py` **lines 152–168** — `_TOOL_TIMEOUTS` dict

Controls the HTTP request timeout (seconds) when calling SAJHA for each named tool. Default is 30s. Add slow tools (e.g. large SEC filing extractors) here.

---

## Q2. How does memory (context) summarisation work?

**All code in this answer is from `agent/summariser.py`.**

### Configuration thresholds
**Lines 33–41:**
```python
_CONTEXT_MAX_TOKENS                    = 200_000   # full model window
_CONTEXT_TRIGGER_TOKENS                = 180_000   # 90% of window — fires here
_CONTEXT_TARGET_PCT                    = 0.18      # compress down to 18% (~36k tokens)
_CONTEXT_TAIL_MESSAGES                 = 6         # exchange units always kept verbatim
_CONTEXT_MIN_EXCHANGES_BETWEEN_SUMMARIES = 20      # anti-spam guard
_TARGET_TOKENS = int(200_000 * 0.18)               # = 36,000 tokens
```

### Token counting
**Lines 48–84** — function `count_tokens_accurate(messages)`

- Plain text content: `len(content) // 4` chars-per-token (**line 81**)
- JSON/list content (tool calls): `len(text) // 2` (**line 77**) — denser encoding
- Per-message overhead: `+4` tokens (**line 83**)
- If `USE_TIKTOKEN=true` env var is set and `tiktoken` is installed: uses `cl100k_base` encoder instead (**lines 54–67**)

### Exchange grouping — the CRITICAL INVARIANT
**Lines 102–158** — class `ExchangeUnit`, function `group_into_exchanges(messages)`

The docstring at **line 108** states:
> CRITICAL INVARIANT: tool_use and tool_result messages are NEVER in different exchange units and are NEVER separated during compression.

Grouping rule (**lines 139–157**): a `HumanMessage` opens a new `ExchangeUnit`. Every `AIMessage` and `ToolMessage` that follows until the next `HumanMessage` belongs to the same unit.

### Trigger check
**Lines 203–217** — inside `compress_context(messages, system_prompt)`

```python
tokens_before = get_total_context_tokens(system_prompt, messages)
if tokens_before < _CONTEXT_TRIGGER_TOKENS:
    return messages, None, {}    # no-op
```
**Line 210**: if total units ≤ 6 (not enough to compress), it logs a warning and returns without compressing. `MessageTrimmer` (a separate middleware) is the last-resort fallback.

### Anti-spam guard
**Lines 332–334** — inside `SummarisationMiddleware._run()`:
```python
exchanges_since_last = current_count - last_summary
if exchanges_since_last < _CONTEXT_MIN_EXCHANGES_BETWEEN_SUMMARIES:
    return None   # too soon after last compression
```

### Compression logic
**Lines 219–244** — still inside `compress_context()`:
```python
tail_units = units[-6:]      # last 6 exchange units — kept exactly as-is
head_units = units[:-6]      # older exchanges — sent to LLM for compression
```
`_call_summarizer_llm()` at **line 165** formats head messages as `[TYPE]: content` lines and invokes the LLM with a target summary budget of `max(2000, _TARGET_TOKENS - tail_tokens)` tokens.

The summary is wrapped in a `SystemMessage` (**lines 236–242**):
```python
SystemMessage(content=(
    f'## Conversation Summary\n\n{summary_text}\n\n'
    f'---\n*{len(head_messages)} earlier messages summarized — '
    f'{len(head_units)} exchanges compressed*'
))
```
The new history returned to LangGraph is `[summary_msg] + tail_messages` (**line 244**).

### State patch returned to agent_server.py
**Lines 347–351** — when compression fires, `SummarisationMiddleware._run()` returns:
```python
{
    'messages': new_messages,
    '_summary_occurred': True,
    'exchanges_compressed': N,
    'tokens_before': X,
    'tokens_after': Y,
}
```
`agent_server.py` reads `_summary_occurred` to emit the SSE event `summary_occurred` to the frontend.

---

## Q3. How are file system paths generated at runtime from user ID and worker?

### Stage 1 — ContextVar set per request
**File:** `agent_server.py` **line 2585**
```python
ctx_token = _worker_ctx.set({
    **worker,                          # all fields from workers.json for this worker
    'user_id': payload['user_id'],
    'thread_id': thread_id,
})
```
`_worker_ctx` is a Python `ContextVar` defined at **`agent/tools.py` line 55**:
```python
_worker_ctx: ContextVar[dict] = ContextVar('worker_ctx', default={})
```
A `ContextVar` propagates automatically to every coroutine spawned within the same async task — no manual passing required.

### Stage 2 — Worker paths come from workers.json
**File:** `agent_server.py` **lines 388–417** — function `_resolve_worker_path(worker, section, rel='')`

The worker dict (from `workers.json`) contains path fields like `my_data_path`, `domain_data_path`, etc. This function maps section names to those fields:
```python
mapping = {
    'domain_data': dd,                                         # line 397
    'uploads':     dd.rstrip('/') + '/uploads',               # line 398
    'my_data':     worker.get('my_data_path', './data/uploads'),# line 403
    'common':      worker.get('common_data_path', './data/common'),# line 404
    ...
}
root = (base / raw.lstrip('./')).resolve()   # absolute path, line 409
```
`base` is `pathlib.Path(_LEGACY_BASE)` — the `archive/sajhamcpserver-v2.9.8-fork/` directory.

### Stage 3 — User ID appended for upload section
**File:** `agent_server.py` **lines 1798–1824** — function `_resolve_fs_path(worker, user_id, section, rel='')`

```python
if section == 'uploads':
    raw = worker.get('my_data_path', './data/uploads')
    root = (base / raw.lstrip('./')).resolve() / user_id   # line 1817
    root.mkdir(parents=True, exist_ok=True)                # line 1818
```
For `w-market-risk` + `risk_agent` this resolves to:
```
archive/sajhamcpserver-v2.9.8-fork/data/workers/w-market-risk/my_data/risk_agent/
```

### Stage 4 — Paths sent to SAJHA as HTTP headers
**File:** `agent/tools.py` **lines 60–96** — function `_service_headers()`

```python
ctx = _worker_ctx.get()
headers['X-Worker-Id']                 = ctx['worker_id']           # line 77
headers['X-User-Id']                   = ctx['user_id']             # line 79
headers['X-Worker-Data-Root']          = ctx['domain_data_path']    # line 81
headers['X-Worker-Common-Root']        = ctx['common_data_path']    # line 83
headers['X-Worker-My-Data-Root']       = ctx['my_data_path'] + '/' + uid  # line 88
headers['X-Worker-Verified-Workflows'] = ctx['workflows_path']      # line 93
```

### Stage 5 — Paths also embedded in tool arguments
**File:** `agent/tools.py` **lines 99–134** — function `_worker_context_for_args()`

```python
ctx = _worker_ctx.get() or {}
my_data = ctx.get('my_data_path', '')
if my_data and uid:
    my_data = my_data.rstrip('/') + '/' + uid    # user_id appended here, line 125
return {
    'worker_id':         ctx.get('worker_id', ''),
    'user_id':           uid,
    'domain_data_path':  _abs(ctx.get('domain_data_path', '')),
    'common_data_path':  _abs(ctx.get('common_data_path', '')),
    'my_data_path':      _abs(my_data),
    'workflows_path':    _abs(ctx.get('workflows_path', '')),
    'my_workflows_path': _abs(ctx.get('my_workflows_path', '')),
}
```
`_abs()` at **line 113** converts relative paths to absolute by resolving against `repo_root / LEGACY_FORK_BASE`. This dict is injected as `_worker_context` in every tool's JSON arguments.

### How tools read the paths — two methods

**Method A — from HTTP headers** (used by tools that receive the SAJHA `request` object):
**File:** `tools-pack/lib/worker_ctx.py` **lines 17–40** — `HEADER_MAP` + `get_worker_ctx(request)`
```python
HEADER_MAP = {
    'worker_id':        'X-Worker-Id',
    'user_id':          'X-User-Id',
    'domain_data_path': 'X-Worker-Data-Root',
    'common_data_path': 'X-Worker-Common-Root',
    'my_data_path':     'X-Worker-My-Data-Root',
    ...
}
headers = {k: request.headers.get(v, '') for k, v in HEADER_MAP.items()}
```

**Method B — from arguments dict** (used by `file_read`, `pdf_read`, etc.):
**File:** `tools-pack/impl/_operational_base.py` **lines 13–23** — `get_roots(arguments)`
```python
ctx     = arguments.get('_worker_context') or {}
domain  = Path(ctx.get('domain_data_path', '')).resolve()
my_data = Path(ctx.get('my_data_path', '')).resolve()
common  = Path(ctx.get('common_data_path', '')).resolve()
return domain, my_data, common
```

---

## Q4. How does Canvas work (frontend + backend)?

### Canvas Path A — `[CANVAS]` marker in streamed LLM text

**File:** `agent_server.py` **lines 2606–2678** — inside the `stream()` async generator

The generator maintains two variables:
- `_canvas_streaming = False` (**line 2606**) — whether canvas mode is active
- `_text_pending = ''` (**line 2609**) — buffer of text not yet emitted

On every streamed text token (**lines 2643–2678**):
```python
_text_pending += _rc
marker = _text_pending.find('[CANVAS]')      # line 2650
if marker >= 0:
    before = _text_pending[:marker]          # text before [CANVAS] → chat bubble
    if before:
        yield f"data: {json.dumps({'type': 'text', 'text': before})}\n\n"
    rest = _text_pending[marker + 8:]        # skip the 8-char marker
    nl = rest.find('\n')                     # first newline = end of canvas title
    if nl >= 0:
        _canvas_title = rest[:nl].strip() or 'Report'
        _canvas_streaming = True
        yield f"data: {json.dumps({'type': 'canvas_stream_start', 'title': _canvas_title})}\n\n"
```
Once `_canvas_streaming = True` (**line 2645**), all subsequent chunks go to `canvas_stream_chunk` events instead of `text` events — for the rest of that turn.

**Boundary guard** (**line 2673**): when no `[CANVAS]` marker is found, only the first `len(_text_pending) - 8` chars are flushed. The last 8 chars are kept buffered in case `[CANVAS]` is split across two token deliveries.

The LLM decides whether to write `[CANVAS]`. There is no programmatic trigger — it is driven purely by the system prompt instructions.

### Canvas Path B — `_chart_ready` flag from tool output

**File:** `agent_server.py` **lines 2696–2724** — inside the `on_tool_end` event handler

```python
if isinstance(output, dict) and output.get('_chart_ready'):     # line 2696
    if output.get('html_file'):                                  # line 2698
        chart_url = '/api/fs/charts/' + output['html_file']
        yield f"data: {json.dumps({'type': 'canvas', 'canvas_type': 'chart', 'chart_url': chart_url})}\n\n"
    elif output.get('figures'):                                  # line 2711
        first_fig = output['figures'][0]
        yield f"data: {json.dumps({'type': 'canvas', 'canvas_type': 'chart', 'chart_url': first_fig['url']})}\n\n"
```

**Where `_chart_ready` is set:**
**File:** `agent/tools.py` **line 189** — inside `_truncate_result()`:
```python
stripped['_chart_ready'] = True
```
This is set automatically for any tool whose name appears in `_HTML_OUTPUT_TOOLS` (**line 171**: `generate_chart`, `python_execute`, `python_run_script`, etc.). The LLM never sees or sets this flag — it is injected by the agent's tool-processing code.

### Summary: who decides what

| Trigger | Decision maker | File & line | SSE event emitted |
|---|---|---|---|
| LLM writes `[CANVAS]` | LLM (system prompt) | `agent_server.py:2650` | `canvas_stream_start`, then `canvas_stream_chunk` |
| Tool returns `_chart_ready: True` | Tool result processing | `agent/tools.py:189` → `agent_server.py:2696` | `canvas` with `chart_url` |

---

## Q5. How does agent communication work? When does the agent create sub-agents?

### Where `agent_mode` is read and the `task` tool is conditionally added
**File:** `agent_server.py` **lines 2546–2557**
```python
if agent_mode == 'multi':
    from agent.sub_agent_tool import create_task_tool
    import agent.agent as _ag
    task_tool = create_task_tool(
        parent_tools=tools,
        parent_worker_ctx={**worker, 'user_id': payload['user_id']},
        llm=_ag.llm,
        create_agent_fn=create_agent_for_worker,
    )
    agent_instance = create_agent_for_worker(system_prompt, tools + [task_tool], extra_middleware=extra_mw)
else:
    agent_instance = create_agent_for_worker(system_prompt, tools, extra_middleware=extra_mw)
```
`agent_mode` is a field in `workers.json` for each worker. In single mode, `task_tool` is never created. In multi mode, it is appended to the tool list — the LLM can then see and call it.

### Where `task()` tool is defined
**File:** `agent/sub_agent_tool.py` **lines 103–242** — decorated with `@tool` at **line 103**

Signature (**lines 104–111**):
```python
async def task(
    description: str,         # 3-5 word label shown in UI progress card
    prompt: str,              # full instruction for the sub-agent
    tool_call_id: Annotated[str, InjectedToolCallId],
    tools: Optional[list[str]] = None,    # glob patterns to filter sub-agent tools
    max_turns: int = 20,
    timeout_seconds: int = 120,
    max_result_chars: int = 8000,
) -> str:
```

### Step-by-step inside `task()` when the lead agent calls it

**Step 1 — Filter sub-agent tools by glob patterns**
**Lines 138–146:**
```python
if tools:
    filtered_names = {name for name in _tool_index
                      if any(fnmatch(name, pat) for pat in tools)}
    sub_tools = [t for t in parent_tools if t.name in filtered_names]
else:
    sub_tools = list(parent_tools)   # all parent tools
```

**Step 2 — Remove `task` itself (recursion guard)**
**Line 149:**
```python
sub_tools = [t for t in sub_tools if t.name != "task"]
```

**Step 3 — Create and launch `SubAgentExecutor` (non-blocking)**
**Lines 154–166:**
```python
executor = SubAgentExecutor(
    prompt=prompt,
    tools=sub_tools,
    parent_worker_ctx=parent_worker_ctx,
    llm=llm,
    create_agent_fn=create_agent_fn,
    max_result_chars=max_result_chars,
    timeout_seconds=timeout_seconds,
)
executor.execute_async(task_id)   # starts in a thread pool, returns immediately
```

**Step 4 — Emit `task_started` then poll every 5 seconds**
**Lines 172–238:**
```python
writer({"type": "task_started", "task_id": task_id, "description": description})  # line 172
_POLL_INTERVAL = 5.0                                                                # line 175
while True:
    await asyncio.sleep(_POLL_INTERVAL)
    new_messages = SubAgentExecutor.poll_messages(task_id)
    for msg in new_messages:
        writer({"type": "task_running", ...})
    status = SubAgentExecutor.get_status(task_id).get("status")
    if status == "completed":
        writer({"type": "task_completed", ...})
        return status_info.get("result") or ""     # returned to lead agent as tool result
    elif status == "failed":  ...
    elif status == "timed_out": ...
    elif status == "not_found": ...
    # "running" → keep polling
```

### SSE writer ContextVar
**File:** `agent/sub_agent_tool.py` **lines 53–55:**
```python
_sse_writer_ctx: ContextVar[Callable[[dict], None]] = ContextVar(
    "sse_writer_ctx", default=lambda evt: None
)
```
Set in `agent_server.py` at **line 2589** before `astream_events` is called:
```python
_sse_queue = _asyncio.Queue()
_sse_token = _set_stream_writer(_sse_queue.put_nowait)
```
The queue is drained on every iteration of the event loop at **lines 2613–2628**.

---

## Q6. Most efficient way to create a new tool similar to IRIS tools

The IRIS tools follow a strict 3-file pattern. Creating a new similar tool means creating 3 files and restarting SAJHA. Nothing else changes.

### File 1 — Shared data helper

**Reference:** `tools-pack/lib/iris_base.py` (the model to copy)

Key elements to replicate:

**`iris_base.py` line 22** — import `get_data_layers` from `worker_ctx`:
```python
from tools_pack_lib.worker_ctx import get_data_layers
```

**`iris_base.py` lines 31–32** — per-worker cache:
```python
_CACHE: Dict[str, Dict[str, Any]] = {}   # key = worker_id
```

**`iris_base.py` lines 53–68** — `iris_csv_path(ctx)` searches all data layers:
```python
for _, root in get_data_layers(ctx, 'all'):   # my_data → domain_data → common
    candidate = os.path.join(root, 'iris/iris_combined.csv')
    if os.path.isfile(candidate):
        return candidate
```
`get_data_layers()` is in **`tools-pack/lib/worker_ctx.py` lines 43–54**. It returns `[(name, path), ...]` for `my_data`, `domain_data`, `common` — in that order — skipping any empty paths.

**`iris_base.py` lines 71–84** — `get_df(ctx)` with per-worker caching:
```python
worker_id = ctx.get('worker_id', '')
path = iris_csv_path(ctx)
entry = _CACHE.get(worker_id)
if entry is None or entry['path'] != path:
    df = pd.read_csv(path, encoding='latin1', low_memory=False)
    _CACHE[worker_id] = {'df': df, 'path': path}
return _CACHE[worker_id]['df']
```
Cache key is `worker_id` so two different workers with different CSVs never share a DataFrame.

**Your version:** create `tools-pack/lib/your_data_base.py`. Replace the CSV relative path (`iris/iris_combined.csv`) with your file's path relative to the data layer roots.

### File 2 — Tool implementation

**Reference:** `tools-pack/impl/iris_search_counterparties.py`

**Line 11** — base class from upstream SAJHA package:
```python
from sajha.tools.base_mcp_tool import BaseMCPTool
```

**Lines 13–18** — import helpers from your lib file:
```python
from tools_pack_lib.iris_base import get_df, latest_date, validate_date, clean_row
```
(In your new tool, import from `tools_pack_lib.your_data_base` instead.)

**Line 48** — `execute()` signature:
```python
def execute(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
```

**Line 49** — how to get worker context inside execute:
```python
ctx = arguments.get('_worker_context') or {}
```

**Lines 51–53** — how to handle missing data gracefully:
```python
try:
    default_date = latest_date(ctx)
except FileNotFoundError as exc:
    return {'error': True, 'error_code': 'NO_DATA', 'message': str(exc)}
```

**Lines 65–66** — standard pattern: get df, filter by date:
```python
df = get_df(ctx)
df = df[df['Date'] == date]
```

**Your version:** create `tools-pack/impl/your_tool.py`. Import from `tools_pack_lib.your_data_base`. The `execute()` signature and `_worker_context` extraction are identical.

### File 3 — Tool manifest

**Reference:** `tools-pack/configs/iris_search_counterparties.json`

**Line 3** — `implementation` is the Python dotted import path:
```json
"implementation": "tools_pack_impl.iris_search_counterparties.IrisSearchCounterparties"
```
This works because `tools-pack/tools_pack_impl/__init__.py` sets `__path__` to point at `tools-pack/impl/`. So `tools_pack_impl.iris_search_counterparties` resolves to `tools-pack/impl/iris_search_counterparties.py`.

**Line 15** — `_worker_context` must be declared in the input schema so SAJHA passes it through:
```json
"_worker_context": {"type": "object", "description": "Injected by agent — worker scope dict"}
```

**Your version:** create `tools-pack/configs/your_tool.json`. The only fields that must change are `name`, `description`, `implementation` (point to your class), and `inputSchema` (your tool's parameters).

### After creating the 3 files
Restart SAJHA. It scans every `.json` file in `tools-pack/configs/` at startup. The `implementation` string is resolved via `importlib.import_module`. No changes to `agent/`, `agent_server.py`, `tools_pack_impl/__init__.py`, or `tools_pack_lib/__init__.py` are needed.

---

## Q7. How do operational tools know which folder to work in?

### The single entry point for all operational tools
**File:** `tools-pack/impl/_operational_base.py` **lines 13–23** — `get_roots(arguments)`
```python
def get_roots(arguments: Dict) -> Tuple[Optional[Path], Optional[Path], Optional[Path]]:
    ctx     = arguments.get('_worker_context') or {}
    domain  = (ctx.get('domain_data_path') or '').strip().rstrip('/')
    my_data = (ctx.get('my_data_path')     or '').strip().rstrip('/')
    common  = (ctx.get('common_data_path') or '').strip().rstrip('/')
    return (
        Path(domain).resolve()  if domain  else None,
        Path(my_data).resolve() if my_data else None,
        Path(common).resolve()  if common  else None,
    )
```
Every operational tool calls this as its first line. The three `Path` objects it returns are the only folders the tool ever touches. All three are absolute paths because `_worker_context_for_args()` (**`agent/tools.py` line 113**) resolved them before injection.

### How `file_read` uses these roots
**File:** `tools-pack/impl/file_read.py` **lines 84–105**
```python
domain, my_data, common = get_roots(arguments)
roots = {'domain_data': domain, 'my_data': my_data, 'common': common}

if not section:
    bare = Path(path).name
    for sec, root in roots.items():    # iterates domain_data first, then my_data, then common
        if root is None:
            continue
        candidate = root / bare
        if candidate.exists():
            section = sec
            break
        for sub in root.iterdir():     # one level of subdirectory search
            if sub.is_dir() and (sub / bare).exists():
                section = sec
                path = str((sub / bare).relative_to(root))
                break
```
When the caller omits `section`, the tool searches all three roots in dictionary order. Because `my_data_path` already has `/user_id` appended (done at **`agent/tools.py` line 125**), the user's personal upload folder is searched separately from the shared domain data.

### `find_file()` helper for bare filename search
**File:** `tools-pack/impl/_operational_base.py` **lines 45–64**
```python
def find_file(name, *roots):
    bare = os.path.basename(name)
    for root in roots:
        if root and (root / bare).exists():
            return root / bare        # exact match at root level
        for sub in root.iterdir():
            if sub.is_dir() and (sub / bare).exists():
                return sub / bare     # match one directory level deep
    return None
```
This is why asking "read NUMPY CHEATSHEET.pdf" without specifying a subfolder works — the tool finds the file by bare filename even if it is inside a subdirectory.

### `safe_path()` — path traversal guard
**File:** `tools-pack/impl/_operational_base.py` **lines 26–42**
```python
def safe_path(path_str, *allowed_roots):
    p = Path(path_str).resolve()
    for root in allowed_roots:
        try:
            p.relative_to(root)   # raises ValueError if p is outside root
            return p
        except ValueError:
            continue
    return None   # path is outside all allowed roots
```
Called before any file read/write to prevent directory traversal attacks.

### The `section` parameter
`file_read`'s input schema (**`tools-pack/impl/file_read.py` lines 63–66**) defines `section` as:
```python
'section': {'type': 'string', 'enum': ['domain_data', 'my_data', 'common']}
```
When `section` is provided, **line 112** selects only that root from the `roots` dict. When absent, all three are searched in order.

---

## Q8. When a user uploads a document via chat, where does it land? Is it immediately available?

### The upload endpoint
**File:** `agent_server.py` **lines 1872–1897**
```python
@app.post('/api/fs/{section}/upload')
async def fs_upload(
    section: str,
    path: str = '',
    batch_id: str = '',
    file: UploadFile = File(...),
    payload: dict = Depends(require_jwt),
):
```
Chat file uploads call this with `section = 'uploads'`.

### How the destination folder is resolved
**File:** `agent_server.py` **lines 1884–1885** (calls `_resolve_fs_path`):
```python
root   = _resolve_fs_path(worker, uid, section)          # root = my_data/{user_id}/
folder = _resolve_fs_path(worker, uid, section, path) if path else root
```

`_resolve_fs_path` is at **lines 1798–1825**. For `section = 'uploads'` it does:
```python
raw  = worker.get('my_data_path', './data/uploads')      # from workers.json
base = pathlib.Path(_LEGACY_BASE)                        # archive/sajhamcpserver-v2.9.8-fork/
root = (base / raw.lstrip('./')).resolve() / user_id     # line 1817
root.mkdir(parents=True, exist_ok=True)                  # line 1818
```

For `w-market-risk` / `risk_agent` this resolves to:
```
archive/sajhamcpserver-v2.9.8-fork/data/workers/w-market-risk/my_data/risk_agent/
```

### How the file is written
**File:** `agent_server.py` **lines 1888–1892**:
```python
safe_fname = pathlib.Path(file.filename).name            # strips any path prefix
dest = folder / safe_fname
await _stream_upload(file, dest)                         # writes in 64KB chunks synchronously
if not batch_id:
    _build_and_sync(str(root))                           # reindexes immediately
```
`_build_and_sync()` updates the BM25 file index before the `200 OK` response is returned. The file is on disk and indexed by the time the upload confirms in the UI.

### Is it immediately available to agent tools?
Yes. When the agent processes the very next message, `_worker_context_for_args()` (**`agent/tools.py` lines 123–125**) builds `my_data_path` as:
```python
my_data = ctx.get('my_data_path', '')
if my_data and uid:
    my_data = my_data.rstrip('/') + '/' + uid
```
This is the same absolute path the file was written to. `get_roots()` (**`tools-pack/impl/_operational_base.py` line 17**) returns it as the `my_data` root. `file_read`, `pdf_read`, `list_directory`, and `bm25_search` all call `get_roots()` first and will find the file on first search.

### Is the file embedded in the chat message?
No. The upload and the text message are separate HTTP requests. The text message carries only the typed query string (`req.query` at **`agent_server.py` line 2603**). The file is stored on disk and found by the agent via filesystem search. If you type "summarise report.pdf" after uploading it, the agent calls `file_read` or `pdf_read` with `path="report.pdf"`, `get_roots()` returns `my_data/risk_agent/` as the first root, and `find_file()` locates the file.

### File size limit and allowed types
**File:** `agent_server.py` — upload size limit is 50 MB (configured in server properties). Allowed extensions enforced by the frontend: `pdf`, `docx`, `xlsx`, `csv`, `txt`, `parquet`, `md`, `json`, `png`, `jpg`, `jpeg`.

---

*All file paths are relative to the repository root: `mcp-intelligence-agent/`.*
*Code references verified against the local repository state on 2026-05-18.*
