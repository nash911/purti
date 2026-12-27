const PLAYBACK_RATE = 24000;

const button = document.getElementById("call");
const languageSelect = document.getElementById("language");
const nameInput = document.getElementById("name");
const recordedNotice = document.getElementById("recorded");
const forgetButton = document.getElementById("forget");
const callStatus = document.getElementById("call-status");
const transcript = document.getElementById("transcript");

let call = null;
let visitor = { name: "", remembered: false, recorded: false };

const voiceUrl = (window.PURTI_CONFIG?.PUBLIC_VOICE_WS_URL || "ws://localhost:8001").replace(/\/$/, "");

// Kept in this browser, so Purti remembers a returning visitor and nobody else can see it.
function sessionId() {
  let id = localStorage.getItem("purti-session");
  if (!id) {
    id = crypto.randomUUID();
    localStorage.setItem("purti-session", id);
  }
  return id;
}

class Call {
  async start(language, name) {
    // Ask for the microphone first, so a refusal never opens a connection.
    this.microphone = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    this.audio = new AudioContext();
    await this.audio.resume();
    await this.audio.audioWorklet.addModule("/audio-worklet.js");

    this.socket = new WebSocket(`${voiceUrl}/ws/voice/${sessionId()}?language=${language}`);
    this.socket.binaryType = "arraybuffer";
    this.socket.onmessage = ({ data }) =>
      typeof data === "string" ? this.handleMessage(JSON.parse(data)) : this.play(data);
    await new Promise((resolve, reject) => {
      this.socket.onopen = resolve;
      this.socket.onclose = () => reject(new Error("connection failed"));
    });
    this.socket.send(JSON.stringify({ name }));
    this.socket.onclose = ({ code }) =>
      endCall(code === 1013 ? "All lines are busy. Please try again in a few minutes." : "Call ended.");

    this.encoder = new AudioWorkletNode(this.audio, "microphone", { numberOfOutputs: 0 });
    this.encoder.port.onmessage = ({ data }) => {
      if (this.socket.readyState === WebSocket.OPEN) this.socket.send(data);
    };
    this.audio.createMediaStreamSource(this.microphone).connect(this.encoder);
  }

  handleMessage(message) {
    if (message.type === "clear") this.stopPlayback();
    if (message.type === "transcript") addLine(message);
  }

  play(data) {
    const samples = new Int16Array(data);
    const buffer = this.audio.createBuffer(1, samples.length, PLAYBACK_RATE);
    buffer.copyToChannel(Float32Array.from(samples, (sample) => sample / 0x8000), 0);
    const source = this.audio.createBufferSource();
    source.buffer = buffer;
    source.connect(this.audio.destination);
    // A small lead hides uneven network delivery.
    this.playAt = Math.max(this.playAt ?? 0, this.audio.currentTime + 0.06);
    source.start(this.playAt);
    this.playAt += buffer.duration;
    this.playing ??= new Set();
    this.playing.add(source);
    source.onended = () => this.playing.delete(source);
  }

  stopPlayback() {
    this.playing?.forEach((source) => source.stop());
    this.playAt = 0;
  }

  close() {
    if (this.socket) {
      this.socket.onclose = null;
      this.socket.onmessage = null;
      this.socket.close();
    }
    this.microphone?.getTracks().forEach((track) => track.stop());
    if (this.audio && this.audio.state !== "closed") this.audio.close();
  }
}

function addLine({ speaker, text, language }) {
  const line = document.createElement("li");
  const name = document.createElement("span");
  name.className = "speaker";
  name.textContent = speaker === "agent" ? "Purti" : "You";
  const words = document.createElement("span");
  words.lang = language;
  words.textContent = text;
  line.append(name, words);
  transcript.append(line);
  line.scrollIntoView({ block: "nearest" });
}

function visitorRequest(method) {
  return fetch(`${voiceUrl.replace(/^ws/, "http")}/visitors/${sessionId()}`, { method });
}

// The name can be typed until Purti knows it. "Forget Me" makes it possible again.
function showVisitor() {
  const busy = call !== null;
  if (visitor.name) nameInput.value = visitor.name;
  nameInput.disabled = busy || visitor.name !== "";
  recordedNotice.hidden = !visitor.recorded;
  forgetButton.hidden = !visitor.remembered;
  forgetButton.disabled = busy;
}

async function loadVisitor() {
  try {
    const response = await visitorRequest("GET");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    visitor = await response.json();
    if (!visitor.remembered) nameInput.value = "";
  } catch (error) {
    console.error("Could not check what Purti remembers:", error);
  }
  showVisitor();
}

async function forgetMe() {
  if (!confirm("Delete everything Purti remembers about you? This cannot be undone.")) return;
  forgetButton.disabled = true;
  try {
    const response = await visitorRequest("DELETE");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
  } catch (error) {
    console.error("Could not forget the visitor:", error);
    callStatus.textContent = "Could not delete your data. Please try again.";
    showVisitor();
    return;
  }
  visitor = { ...visitor, name: "", remembered: false };
  nameInput.value = "";
  transcript.replaceChildren();
  callStatus.textContent = "Purti has forgotten you.";
  showVisitor();
  nameInput.focus();
}

async function startCall() {
  button.disabled = true;
  languageSelect.disabled = true;
  transcript.replaceChildren();
  callStatus.textContent = "Connecting…";
  call = new Call();
  showVisitor();
  try {
    await call.start(languageSelect.value, visitor.name ? "" : nameInput.value.trim());
    callStatus.textContent = "Connected. Just start talking.";
    button.textContent = "End call";
    button.disabled = false;
  } catch (error) {
    console.error("Could not start the call:", error);
    endCall(
      error.name === "NotAllowedError"
        ? "Purti needs your microphone. Please allow it and try again."
        : "Could not connect. Please try again.",
    );
  }
}

function endCall(message) {
  call?.close();
  call = null;
  callStatus.textContent = message;
  button.textContent = "Call the agent";
  button.disabled = false;
  languageSelect.disabled = false;
  loadVisitor();
}

button.addEventListener("click", () => (call ? endCall("Call ended.") : startCall()));
forgetButton.addEventListener("click", forgetMe);
loadVisitor();
