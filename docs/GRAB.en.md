# Grab module (GPU rental)

English summary. 中文说明见 [GRAB.md](GRAB.md).

The GPU rental feature comes from [AutoDL Grab](https://github.com/CassianW86/AutoDLGrab) and now lives inside this repository as the `grab\` package. It runs in the same FastAPI application as the SSH manager.

## Layout

| File | Purpose |
| --- | --- |
| `grab\app.py` | FastAPI app, routes, lifespan, single-instance lock |
| `grab\engine.py` | Task state machine, retries, order reconciliation |
| `grab\market.py` | AutoDL market adapter, candidate filtering, pricing, submission |
| `grab\schedule.py` | Immediate / daily / one-off scheduling windows |
| `grab\bridge.py` | Read-only browser-extension bridge |
| `grab\extension\` | Unpacked browser extension |
| `grab\asset\success.aiff` | Success sound on macOS |

All resource paths are resolved relative to the `grab\` package directory. `grab\extension\request.js` is required at runtime and must not be removed.

## Endpoints

Page: `http://127.0.0.1:8765/`

- `GET /api/task`, `GET /api/options`, `GET /api/regions`, `GET /api/instances`
- `POST /api/login`, `POST /api/preview`, `POST /api/start`
- `POST /api/interval`, `POST /api/stop`, `POST /api/resume`, `POST /api/resolve`
- `POST /bridge/connect`, `POST /bridge/next`, `POST /bridge/reply`

## Login modes

| Mode | How | Capability |
| --- | --- | --- |
| Dedicated browser | Click "open AutoDL login" and sign in in the dedicated window | Query, price, create one instance |
| Browser extension | Open the extension from a signed-in AutoDL tab | Read-only queries |

While an extension bridge is connected, starting a rental task is rejected by design.

## Usage

1. Click "load options", pick GPU models and an image.
2. Set GPU count, retry interval and optional hourly budget.
3. "Check match" is a read-only preview and never places an order.
4. "Start" polls the market and submits one pay-as-you-go order when a match appears.

Both create and clone modes are supported. Clone mode requires a cloneable powered-off source instance and re-validates it before every submission.

## Data

- Default directory: `<data root>\grab\` (by default `E:\AutoDL-SSH-Tools\AutoDLToolkit-Data\grab\`), overridable with `AUTODLGRAB_DATA` or `AUTODL_TOOLKIT_DATA_DIR`.
- `browser\` holds the dedicated browser profile and login state.
- `tasks.db` stores the current task state; `worker.lock.db` is an exclusive runtime lock.
- The lock prevents two processes from recovering or submitting the same task.
- Task state is persisted before submission; uncertain responses enter a review phase that looks the instance up by its unique name instead of resubmitting.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Tests use a simulated market: no real AutoDL account, no real order.

## License

MIT, see `LICENSE-AutoDLGrab` in the repository root. Copyright belongs to the original AutoDL Grab authors and contributors.
