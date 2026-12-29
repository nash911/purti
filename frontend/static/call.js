import { stopReading } from "/notices.js";
import { allowSound, clearPanel } from "/panel.js";
import { sessionId, visitorRequest, voiceUrl } from "/session.js";

const PLAYBACK_RATE = 24000;

const button = document.getElementById("call");
const languageSelect = document.getElementById("language");
const languages = [...document.querySelectorAll("#languages button")];
const barName = document.getElementById("bar-name");
const barEnd = document.getElementById("bar-end");
const nameInput = document.getElementById("name");
const recordedNotice = document.getElementById("recorded");
const demoNotice = document.getElementById("demo");
const forgetButton = document.getElementById("forget");
const howToForget = document.getElementById("how-to-forget");
const callStatus = document.getElementById("call-status");
const examples = document.getElementById("examples");

let call = null;
let visitor = { name: "", remembered: false, recorded: false, demo: false };

// Why the voice worker closed a call, if it says so.
const REASONS = {
  1013: "All lines are busy. Please try again in a few minutes.",
  4001: "You are already talking to Purti on your phone. Please end that call first.",
  4002: "This call has ended, because you are now talking to Purti somewhere else.",
};

const EXAMPLES = {
  "kn-IN": [
    "ಪಿಂಚಣಿ ಬಗ್ಗೆ ಒಂದು ಪತ್ರ ಬಂದಿದೆ, ಅದನ್ನ ವಿವರಿಸ್ತೀರಾ?",
    "ನಾಳೆ ಸಂಜೆ ಬೆಂಗಳೂರಿನಿಂದ ಮೈಸೂರಿಗೆ ಯಾವ ಟ್ರೈನ್ ಇದೆ?",
    "ಆಸ್ಪತ್ರೆಗೆ ಫೋನ್ ಮಾಡಿ, ಕಣ್ಣಿನ ಡಾಕ್ಟರ್ ಯಾವಾಗ ಇರ್ತಾರೆ ಅಂತ ಕೇಳಿ.",
  ],
  "hi-IN": [
    "पेंशन के बारे में एक चिट्ठी आई है, समझा दीजिए।",
    "कल शाम बेंगलुरु से मैसूर कौन सी ट्रेन है?",
    "अस्पताल में फ़ोन करके पूछिए, आँखों के डॉक्टर कब मिलेंगे।",
  ],
  "en-IN": [
    "I got a letter about my pension. Can you explain it?",
    "Which trains go from Bengaluru to Mysuru tomorrow evening?",
    "Call the hospital and ask when the eye doctor is in.",
  ],
};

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
    this.socket.onclose = ({ code }) => {
      const reason = REASONS[code] || "Call ended.";
      // Purti can hang up too, so let its goodbye play to the end.
      const left = Math.max(0, (this.playAt ?? 0) - this.audio.currentTime);
      setTimeout(() => this.audio.state !== "closed" && endCall(reason), left * 1000);
    };

    this.encoder = new AudioWorkletNode(this.audio, "microphone", { numberOfOutputs: 0 });
    this.encoder.port.onmessage = ({ data }) => {
      if (this.socket.readyState === WebSocket.OPEN) this.socket.send(data);
    };
    this.audio.createMediaStreamSource(this.microphone).connect(this.encoder);
  }

  handleMessage(message) {
    if (message.type === "clear") this.stopPlayback();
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

// The name can be typed until Purti knows it. "Forget Me" makes it possible again.
function showVisitor() {
  const busy = call !== null;
  if (visitor.name) nameInput.value = visitor.name;
  nameInput.disabled = busy || visitor.name !== "";
  barName.textContent = nameInput.value.trim() || "You";
  barEnd.hidden = !busy;
  languages.forEach((choice) => (choice.disabled = busy));
  recordedNotice.hidden = !visitor.recorded;
  demoNotice.hidden = !visitor.demo;
  forgetButton.hidden = !visitor.remembered;
  // Somebody who phones Purti is known by their phone number, and not by this browser.
  howToForget.textContent = visitor.remembered
    ? visitor.phone_linked
      ? "Press “Forget Me”. This includes everything saved for the phone you linked to this page."
      : "For calls from this page, press “Forget Me”. If you phoned Purti yourself, say “Forget me” in a phone call."
    : "Nothing is saved for this browser at the moment. If you phoned Purti yourself, say “Forget me” in a phone call.";
  forgetButton.disabled = busy;
}

async function loadVisitor() {
  try {
    const response = await visitorRequest();
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    visitor = await response.json();
    if (!visitor.remembered) nameInput.value = "";
  } catch (error) {
    console.error("Could not check what Purti remembers:", error);
  }
  showVisitor();
}

async function forgetMe() {
  const phone = visitor.phone_linked ? " This includes all calls from the phone you linked to this page." : "";
  if (!confirm(`Delete everything Purti remembers about you?${phone} This cannot be undone.`)) return;
  forgetButton.disabled = true;
  try {
    const response = await visitorRequest("", { method: "DELETE" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
  } catch (error) {
    console.error("Could not forget the visitor:", error);
    callStatus.textContent = "Could not delete your data. Please try again.";
    showVisitor();
    return;
  }
  visitor = { ...visitor, name: "", remembered: false, phone_linked: false };
  nameInput.value = "";
  clearPanel();
  callStatus.textContent = "Purti has forgotten you.";
  showVisitor();
  nameInput.focus();
}

async function startCall() {
  button.disabled = true;
  languageSelect.disabled = true;
  stopReading();
  allowSound();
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
  showLanguage(languageSelect.value);
  document.dispatchEvent(new CustomEvent("purti:form", { detail: { open: false } }));
  loadVisitor();
}

button.addEventListener("click", () => (call ? endCall("Call ended.") : startCall()));
forgetButton.addEventListener("click", forgetMe);
document.addEventListener("purti:remembered", loadVisitor);
document.addEventListener("purti:linked", loadVisitor);
languageSelect.addEventListener("change", showExamples);
barEnd.addEventListener("click", () => call && endCall("Call ended."));
document.addEventListener("purti:language", ({ detail }) => call && showLanguage(detail));
languages.forEach((choice) =>
  choice.addEventListener("click", () => {
    languageSelect.value = choice.dataset.language;
    showExamples();
  }),
);

// Before a call, the language to start in. During one, the language that Purti speaks now.
function showLanguage(language) {
  languages.forEach((choice) => choice.setAttribute("aria-pressed", String(choice.dataset.language === language)));
}

function showExamples() {
  showLanguage(languageSelect.value);
  examples.lang = languageSelect.value;
  examples.replaceChildren(
    ...EXAMPLES[languageSelect.value].map((example) => {
      const item = document.createElement("li");
      item.textContent = example;
      return item;
    }),
  );
}

// Purti itself answers at any hour. Only its calls to other places have opening hours.
function showWindow() {
  const config = window.PURTI_CONFIG || {};
  const start = config.DEMO_WINDOW_START_IST || "12:00";
  const end = config.DEMO_WINDOW_END_IST || "00:00";
  const now = new Date().toLocaleTimeString("en-GB", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit" });
  const open = end === "00:00" ? now >= start : start <= end ? now >= start && now < end : now >= start || now < end;
  const name = (time) => ({ "00:00": "midnight", "12:00": "12 noon" })[time] || time;
  document.getElementById("window").textContent =
    `Talk to Purti any time. It can phone clinics and shops from ${name(start)} to ${name(end)}, Indian time: ${open ? "open now" : "closed now"}.`;
}

showExamples();
showWindow();
setInterval(showWindow, 60000);
loadVisitor();
