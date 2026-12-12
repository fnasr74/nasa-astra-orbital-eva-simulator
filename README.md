# ASTRA Orbital EVA OS

One self-contained Python app. It starts a local web server and opens the UI in
your browser. No database server is needed; the SQLite file is created
automatically.

## How to run

Use Python 3.10 or newer. The system `python3` on macOS is 3.9, so use the
newer interpreter:

```bash
python3.14 demo2.py
# or, to choose a port:
PORT=8050 python3.14 demo2.py
```

Then open the printed URL (default `http://127.0.0.1:8050`). Press Ctrl+C to
stop.

If a port is busy, set `PORT`, for example `PORT=8051 python3.14 demo2.py`.
`PORT=0` (sometimes set by the environment) is ignored and the default port
is used.

## Notes

- The 3D astronaut model is downloaded on first run if it is not already
  present.
- Data is stored in `astra_spatial.db` next to the script.
- Incident reports are appended to `astra_incidents.jsonl`.
- Set `ASTRO_AI=0` to disable the AI health monitor.
- Set `ASTRO_RAMP_TAU` (seconds) to change how fast physiology ramps up.