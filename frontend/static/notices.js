// Notices shared on the page: a sample, a file, or a link.
import { keepPaper } from "/form.js";
import { allowSound } from "/panel.js";
import { visitorRequest } from "/session.js";

const language = document.getElementById("language");
const status = document.getElementById("notice-status");
const fileInput = document.getElementById("file");
const linkForm = document.getElementById("link-form");
const linkInput = document.getElementById("link");
const controls = [...document.querySelectorAll("#samples button, #link-form button, #file, #link")];
const LARGEST = 10 * 1024 * 1024;

let reading = null;

function play(base64) {
  reading?.pause();
  reading = new Audio(`data:audio/wav;base64,${base64}`);
  reading.play().catch(() => {});
}

export const stopReading = () => reading?.pause();

async function share(send) {
  allowSound();
  stopReading();
  controls.forEach((control) => (control.disabled = true));
  status.textContent = "Reading the notice…";
  try {
    const response = await send(`?language=${language.value}`);
    const answer = await response.json().catch(() => ({}));
    if (!response.ok) {
      status.textContent = typeof answer.detail === "string" ? answer.detail : "That did not work. Please try again.";
      return;
    }
    status.textContent = answer.on_call
      ? "Purti is telling you about it now."
      : "Done. Call Purti to ask about it or get help with it.";
    if (answer.audio) play(answer.audio);
    document.dispatchEvent(new Event("purti:remembered"));
  } catch (error) {
    console.error("Could not share the notice:", error);
    status.textContent = "Could not reach Purti. Please try again.";
  } finally {
    controls.forEach((control) => (control.disabled = false));
  }
}

const sendFile = (file, source) => (query) =>
  visitorRequest(`/notices${query}&source=${source}`, {
    method: "POST",
    headers: { "Content-Type": "application/octet-stream" },
    body: file,
  });

document.getElementById("samples").addEventListener("click", ({ target }) => {
  const sample = target.dataset?.sample;
  if (!sample) return;
  share(async (query) => {
    const file = await fetch(`/samples/${sample}.pdf`);
    if (!file.ok) throw new Error(`HTTP ${file.status}`);
    const paper = await file.blob();
    keepPaper(paper, `${sample}.pdf`);
    return sendFile(paper, "sample")(query);
  });
});

fileInput.addEventListener("change", async () => {
  const [file] = fileInput.files;
  if (!file) return;
  if (file.size > LARGEST) {
    status.textContent = "That file is too large. The limit is 10 MB.";
  } else {
    keepPaper(file, file.name);
    await share(sendFile(file, "upload"));
  }
  fileInput.value = "";
});

linkForm.addEventListener("submit", (event) => {
  event.preventDefault();
  keepPaper(null);
  share((query) =>
    visitorRequest(`/notices/link${query}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: linkInput.value }),
    }),
  );
});
