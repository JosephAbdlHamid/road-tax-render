"""
app.py
======

Flask web app that wraps checker.py (the original, non-proxy Cyprus road
tax batch-checking logic) with a browser UI, built for deployment on
Render as a Python web service.

Key differences from a purely local version:

- No fixed uploads/outputs folders shared by everyone. Each upload gets
  its own run_id and its own temp directory, so concurrent users never
  see each other's data.
- Files live under the OS temp directory (not a permanent path), since
  Render's free tier filesystem is ephemeral - that's fine here because
  we only need files to survive for the lifetime of one live run/session,
  not across deploys or restarts.
- Binds to the PORT environment variable Render injects at runtime.
- Designed to run under gunicorn with a single worker + multiple threads
  (see render.yaml / Dockerfile) so all requests for a given run_id hit
  the same process and can share in-memory state.
"""

import os
import time
import uuid
import shutil
import tempfile
import threading

from flask import Flask, request, jsonify, render_template, send_file

import checker

# --------------------------------------------------------------------------
# Setup
# --------------------------------------------------------------------------

app = Flask(__name__)

# All run data lives under the system temp directory in a dedicated
# subfolder. This is ephemeral storage - it disappears on redeploy or
# restart, which is expected and fine for this app's purpose.
BASE_TMP_DIR = os.path.join(tempfile.gettempdir(), "road_tax_runs")
os.makedirs(BASE_TMP_DIR, exist_ok=True)

# How long a finished/idle run's files are kept before being cleaned up
# on the next upload. Keeps the ephemeral disk from slowly filling up
# during a long-lived instance.
RUN_MAX_AGE_SECONDS = 2 * 60 * 60  # 2 hours

# In-memory registry of runs. Guarded by runs_lock since the Flask
# request threads and the background checking threads all touch it.
runs_lock = threading.Lock()
RUNS = {}  # run_id -> {"dir", "input_path", "output_path", "created_at", "state"}


def _fresh_state() -> dict:
    return {
        "running": False,
        "done": False,
        "total": 0,
        "processed": 0,
        "results": [],  # list of {input_line, status, fields}
        "summary": {
            "total": 0,
            "valid": 0,
            "invalid": 0,
            "bad_format": 0,
            "blocked": 0,
            "error": 0,
        },
        "error": None,
    }


def _cleanup_old_runs() -> None:
    """Removes finished runs older than RUN_MAX_AGE_SECONDS from disk and memory."""
    now = time.time()
    with runs_lock:
        stale_ids = [
            run_id
            for run_id, run in RUNS.items()
            if not run["state"]["running"]
            and (now - run["created_at"]) > RUN_MAX_AGE_SECONDS
        ]
        for run_id in stale_ids:
            run = RUNS.pop(run_id, None)
            if run:
                shutil.rmtree(run["dir"], ignore_errors=True)


def run_job(run_id: str) -> None:
    """
    Runs checker.run_batch in a background thread for one specific run,
    updating that run's state as each result comes in.
    """
    with runs_lock:
        run = RUNS.get(run_id)
    if run is None:
        return

    def on_progress(result, index, total, summary):
        with runs_lock:
            current = RUNS.get(run_id)
            if current is None:
                return
            current["state"]["processed"] = index
            current["state"]["total"] = total
            current["state"]["results"].append(result.to_dict())
            current["state"]["summary"] = summary

    try:
        checker.run_batch(run["input_path"], run["output_path"], progress_callback=on_progress)
    except Exception as e:
        with runs_lock:
            current = RUNS.get(run_id)
            if current is not None:
                current["state"]["error"] = str(e)
    finally:
        with runs_lock:
            current = RUNS.get(run_id)
            if current is not None:
                current["state"]["running"] = False
                current["state"]["done"] = True


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/upload", methods=["POST"])
def upload():
    """
    Accepts an uploaded input.txt, creates a brand-new isolated run_id
    for it, and returns that run_id to the frontend. Every later action
    (start/status/download) is scoped to this run_id.
    """
    _cleanup_old_runs()

    if "file" not in request.files:
        return jsonify({"error": "No file was included in the upload"}), 400

    uploaded_file = request.files["file"]
    if uploaded_file.filename == "":
        return jsonify({"error": "No file selected"}), 400

    run_id = uuid.uuid4().hex
    run_dir = os.path.join(BASE_TMP_DIR, run_id)
    os.makedirs(run_dir, exist_ok=True)

    input_path = os.path.join(run_dir, "input.txt")
    output_path = os.path.join(run_dir, "result.txt")
    uploaded_file.save(input_path)

    with runs_lock:
        RUNS[run_id] = {
            "dir": run_dir,
            "input_path": input_path,
            "output_path": output_path,
            "created_at": time.time(),
            "state": _fresh_state(),
        }

    return jsonify({"run_id": run_id, "message": "File uploaded"})


@app.route("/api/start/<run_id>", methods=["POST"])
def start(run_id):
    """Kicks off a batch run for the given run_id in a background thread."""
    with runs_lock:
        run = RUNS.get(run_id)
        if run is None:
            return jsonify({"error": "Unknown run_id - please upload again"}), 404
        if run["state"]["running"]:
            return jsonify({"error": "This run is already in progress"}), 400
        run["state"] = _fresh_state()
        run["state"]["running"] = True

    thread = threading.Thread(target=run_job, args=(run_id,), daemon=True)
    thread.start()

    return jsonify({"message": "Started"})


@app.route("/api/status/<run_id>")
def status(run_id):
    """Polled by the frontend to show live progress and results for one run."""
    with runs_lock:
        run = RUNS.get(run_id)
        if run is None:
            return jsonify({"error": "Unknown run_id"}), 404
        return jsonify(run["state"])


@app.route("/api/download/<run_id>")
def download(run_id):
    """Lets the user download the result.txt produced by this specific run."""
    with runs_lock:
        run = RUNS.get(run_id)

    if run is None or not os.path.exists(run["output_path"]):
        return jsonify({"error": "No results available for this run yet"}), 404

    return send_file(run["output_path"], as_attachment=True, download_name="result.txt")


@app.route("/healthz")
def healthz():
    """Simple health check endpoint (handy for Render / uptime pings)."""
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    # Render injects PORT at runtime; default to 5000 for local runs.
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
