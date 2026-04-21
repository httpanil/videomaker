# VideoMaker V1.3

VideoMaker V1.3 is a Flask web app that creates voice-over videos with:

- manual or auto-downloaded images
- long and short video formats
- animated image motion
- transition effects
- random sound effects
- looping background music
- optional overlay video
- background render jobs with progress polling
- in-page video preview after a successful render
- a clearer public-facing UI with a built-in how-to-use section

## What changed in V1.3

- A finished render can now be previewed in the browser before downloading.
- The landing page was redesigned so first-time users can understand the flow quickly.
- Render deployment defaults were tightened for public hosting.
- Gunicorn is configured for a single app worker so in-memory background job polling stays consistent.
- The Docker image now installs system `ffmpeg` directly for more predictable production behavior.

## Local development

1. Create and activate a virtual environment.
2. Install dependencies with `pip install -r requirements.txt`.
3. Copy `.env.example` to `.env` if you want custom settings.
4. Start the app with `python app.py`.
5. Open `http://127.0.0.1:5000`.

## Important environment variables

- `FLASK_SECRET_KEY`: set this in production.
- `PORT`: web server port.
- `VIDEO_MAKER_WORKERS`: number of background render workers.
- `VIDEO_MAKER_DATA_DIR`: writable folder for exports, uploads, temp files, and cached images.
- `MAX_UPLOAD_MB`: max upload size in MB.
- `WEB_CONCURRENCY`: keep this at `1` unless job state is moved out of memory.
- `GUNICORN_THREADS`: request threads for Gunicorn.
- `GUNICORN_TIMEOUT`: request timeout in seconds.

## Production and Render notes

For the most portable deployment, use the included `Dockerfile` and `render.yaml`.

- Render:
  Use the included Blueprint file.
  It mounts a persistent disk at `/app/data`, which is where exports and uploaded files live.
  Keep `WEB_CONCURRENCY=1` because job progress is stored in memory inside the running web process.
- Railway:
  Deploy with Docker and keep the same single-worker Gunicorn rule unless you replace the in-memory job manager with a shared queue or database.

The Docker path is the safest default because it installs `ffmpeg` and keeps runtime behavior consistent across environments.

## Storage note

Exports and uploaded files live in `VIDEO_MAKER_DATA_DIR`. On hosts with ephemeral filesystems, attach persistent storage if you want exports to survive redeploys or restarts.
