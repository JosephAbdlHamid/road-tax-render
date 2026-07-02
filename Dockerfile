# Use Microsoft's official Playwright + Python image. It already has
# Chromium (and its OS-level dependencies) installed and matched to a
# known Playwright version, which is by far the most reliable way to run
# Playwright on Render's free web service tier - it avoids apt/build
# quirks that can happen with a plain "playwright install --with-deps"
# step on a generic buildpack.
#
# IMPORTANT: the tag version here must match the "playwright" version
# pinned in requirements.txt (both are 1.47.0). If you bump one, bump
# the other to match.
FROM mcr.microsoft.com/playwright/python:v1.47.0-jammy

WORKDIR /app

# Install Python dependencies first (better Docker layer caching).
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application.
COPY . .

# Render sets PORT at runtime; this default is only used for local
# `docker run` testing without -e PORT=...
ENV PORT=10000
EXPOSE 10000

# Single worker with multiple threads: the app keeps run state in an
# in-memory dict, so all requests for a given run_id need to land on the
# same process. Threads let Playwright's blocking calls run in the
# background while /api/status polling requests are still served.
CMD gunicorn --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:$PORT app:app
