# Python port: design

**Goal:** the same module as the Node.js package 1.0.1, for Python apps on Flask and FastAPI. The Node.js version is the frozen reference and is not changed.

**Approaches**

1. Regular calls only: simple, but a refresh inside `async def` blocks every other request.
2. Two implementations, `boto3` and `aioboto3`: twice the code to keep in step, and an extra dependency.
3. **Chosen: one implementation on `boto3`, with regular and `_async` functions.** Each load or refresh runs in its own thread and gives a Future; regular functions wait for it, async ones await it.

**Same as Node.js:** mapping groups and rules, required and default handling, data types, overrides, offline mode, refresh by name with a 5 second gap, error codes, AWS limits, timeouts, and the `check` command.

**Decided for Python**

- `snake_case` names, and `refresh_interval` in seconds.
- An `async` `on_change` runs in the event loop that loaded the store. A regular refresh from that loop is refused, because it would wait forever.
- After a fork (`gunicorn --preload`) the timer restarts and AWS clients are created again in each worker.
- Errors leave the store without their inner traceback, whose local variables hold revealed values.
- Daemon threads, not `ThreadPoolExecutor`, so a stuck request never delays exit.
