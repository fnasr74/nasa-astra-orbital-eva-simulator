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

## Deploy on Railway (public link, no card)

The repo has a `Procfile`. Railway reads it and starts the app for you.

1. Sign in at https://railway.com with your GitHub account.
2. Click **New Project → Deploy from GitHub repo** and pick the
   `nasa-astra-orbital-eva-os` repo.
3. Open the service, click **Settings → Networking → Generate Domain**.
4. Open the `*.up.railway.app` link that Railway gives you.

Notes about the free plan:

- The app sleeps after some minutes with no visitors. The next visit wakes it.
- There is no permanent disk. The database and the incident log start empty
  after each deploy or restart.

## Notes

- The 3D astronaut model is downloaded on first run if it is not already
  present.
- Data is stored in `astra_spatial.db` next to the script.
- Incident reports are appended to `astra_incidents.jsonl`.
- Set `ASTRO_AI=0` to disable the AI health monitor.
- Set `ASTRO_RAMP_TAU` (seconds) to change how fast physiology ramps up.
- Set `HOST=0.0.0.0` to let other machines connect. On a cloud host the app
  does this by itself.