const fileInput = document.getElementById("fileInput");
const uploadBtn = document.getElementById("uploadBtn");
const uploadStatus = document.getElementById("uploadStatus");

const startBtn = document.getElementById("startBtn");
const startStatus = document.getElementById("startStatus");
const progressText = document.getElementById("progressText");

const downloadBtn = document.getElementById("downloadBtn");
const resultsBody = document.getElementById("resultsBody");

const sumTotal = document.getElementById("sumTotal");
const sumValid = document.getElementById("sumValid");
const sumInvalid = document.getElementById("sumInvalid");
const sumBadFormat = document.getElementById("sumBadFormat");
const sumBlocked = document.getElementById("sumBlocked");
const sumError = document.getElementById("sumError");

let currentRunId = null;
let pollTimer = null;
let renderedCount = 0;

// Reads a fetch Response as JSON if possible. If the server (or something
// in front of it, like a stale cached asset or a proxy) returned
// something that isn't JSON, this returns a clear diagnostic object
// instead of throwing an opaque "Unexpected token" SyntaxError.
async function safeJson(res) {
  const rawText = await res.text();
  try {
    return { ok: res.ok, status: res.status, data: JSON.parse(rawText) };
  } catch (err) {
    return {
      ok: false,
      status: res.status,
      data: {
        error:
          `Server returned a non-JSON response (HTTP ${res.status}). ` +
          `This usually means the request never reached the app (stale cached ` +
          `script.js, or the deploy isn't live yet). Raw response: ` +
          rawText.slice(0, 120),
      },
    };
  }
}

uploadBtn.addEventListener("click", async () => {
  if (!fileInput.files.length) {
    uploadStatus.textContent = "Choose a file first.";
    return;
  }

  const formData = new FormData();
  formData.append("file", fileInput.files[0]);

  uploadStatus.textContent = "Uploading...";
  startBtn.disabled = true;

  try {
    const res = await fetch("/api/upload", { method: "POST", body: formData });
    const { ok, data } = await safeJson(res);
    if (!ok) {
      uploadStatus.textContent = "Error: " + (data.error || "upload failed");
      return;
    }
    currentRunId = data.run_id;
    uploadStatus.textContent = data.message + " (run ready).";
    startBtn.disabled = false;
    progressText.textContent = "Ready to start.";
  } catch (err) {
    uploadStatus.textContent = "Upload failed: " + err;
  }
});

startBtn.addEventListener("click", async () => {
  if (!currentRunId) {
    startStatus.textContent = "Upload a file first.";
    return;
  }

  startStatus.textContent = "Starting...";
  resultsBody.innerHTML = "";
  renderedCount = 0;
  downloadBtn.disabled = true;
  resetSummary();

  try {
    const res = await fetch(`/api/start/${currentRunId}`, { method: "POST" });
    const { ok, data } = await safeJson(res);
    if (!ok) {
      startStatus.textContent = "Error: " + (data.error || "could not start");
      return;
    }
    startStatus.textContent = "Running...";
    startPolling();
  } catch (err) {
    startStatus.textContent = "Failed to start: " + err;
  }
});

downloadBtn.addEventListener("click", () => {
  if (!currentRunId) return;
  window.location.href = `/api/download/${currentRunId}`;
});

function resetSummary() {
  sumTotal.textContent = 0;
  sumValid.textContent = 0;
  sumInvalid.textContent = 0;
  sumBadFormat.textContent = 0;
  sumBlocked.textContent = 0;
  sumError.textContent = 0;
}

function updateSummary(summary) {
  sumTotal.textContent = summary.total;
  sumValid.textContent = summary.valid;
  sumInvalid.textContent = summary.invalid;
  sumBadFormat.textContent = summary.bad_format;
  sumBlocked.textContent = summary.blocked;
  sumError.textContent = summary.error;
}

function fieldsToDetails(status, fields) {
  if (status === "VALID") {
    return [
      "Reg: " + (fields["Vehicle registration number"] || ""),
      "Ref: " + (fields["Owners reference number"] || ""),
      "Period: " + (fields["Selected renewal period"] || ""),
      "Info: " + (fields["Renewal info"] || ""),
    ].join("<br>");
  }
  // INVALID / BAD_FORMAT / CAPTCHA_OR_BLOCKED / ERROR all carry a Message field.
  return fields["Message"] || "";
}

function appendResultRow(index, result) {
  const row = document.createElement("tr");
  row.className = "status-" + result.status.toLowerCase();

  const cellIndex = document.createElement("td");
  cellIndex.textContent = index;

  const cellInput = document.createElement("td");
  cellInput.textContent = result.input_line;

  const cellStatus = document.createElement("td");
  cellStatus.textContent = result.status;

  const cellDetails = document.createElement("td");
  cellDetails.innerHTML = fieldsToDetails(result.status, result.fields);

  row.appendChild(cellIndex);
  row.appendChild(cellInput);
  row.appendChild(cellStatus);
  row.appendChild(cellDetails);
  resultsBody.appendChild(row);
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(pollStatus, 1000);
}

async function pollStatus() {
  if (!currentRunId) return;

  try {
    const res = await fetch(`/api/status/${currentRunId}`);
    const { ok, data } = await safeJson(res);

    if (!ok) {
      startStatus.textContent = "Error: " + (data.error || "status unavailable");
      clearInterval(pollTimer);
      return;
    }

    for (let i = renderedCount; i < data.results.length; i++) {
      appendResultRow(i + 1, data.results[i]);
    }
    renderedCount = data.results.length;

    updateSummary(data.summary);

    if (data.total > 0) {
      progressText.textContent = `Processed ${data.processed} of ${data.total}`;
    } else {
      progressText.textContent = "Waiting for results...";
    }

    if (data.error) {
      startStatus.textContent = "Job crashed: " + data.error;
      clearInterval(pollTimer);
      return;
    }

    if (data.done && !data.running) {
      startStatus.textContent = "Finished.";
      downloadBtn.disabled = false;
      clearInterval(pollTimer);
    }
  } catch (err) {
    startStatus.textContent = "Lost connection to server: " + err;
    clearInterval(pollTimer);
  }
}
