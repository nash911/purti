// The live view: everything that happens for this visitor, and the sound of Purti's phone calls.
import { sessionId, voiceUrl } from "/session.js";

const PHONE_RATES = [8000, 24000]; // The place, which is on a phone line, and Purti.
const PHONE_VOLUME = 0.5; // Purti may talk to the visitor at the same time, and is louder.

const events = document.getElementById("events");
const empty = document.getElementById("empty");
const phone = document.getElementById("phone");
const listen = document.getElementById("listen");

const TOOLS = {
  web_search: "Searching the web",
  government_schemes: "Looking up government schemes",
  weather_and_time: "Checking the weather",
  cricket_scores: "Checking the cricket scores",
  trains_between: "Looking for trains",
  train_status: "Checking the train",
  pnr_status: "Checking the ticket",
  find_place: "Looking on the map",
  directions: "Finding the way",
  make_phone_call: "Arranging a phone call",
  tell_phone_call: "Passing this on",
  stop_phone_call: "Ending the phone call",
  explain_document: "Reading the notice",
  remember: "Making a note",
  look_back: "Looking back at earlier calls",
  forget_everything: "Deleting what it knows",
  flag_emergency: "Raising an alert",
};
// What is worth showing of a tool's arguments, in this order.
const DETAILS = ["query", "looking_for", "team", "train", "start", "destination", "date", "town", "name", "where", "who", "goal", "content"];

// Why Purti did not say something to a place. The words themselves never reach this page.
const HELD_BACK = {
  secret: "Purti did not give out a PIN, OTP, password or card number",
  number: "Purti held back a number that you never gave",
  price: "Purti needs your yes before it agrees to this",
  line: "Purti stopped itself from promising that you are on the line",
};
const running = {}; // The rows of tools that have not finished, by name.

let place = "The place";
let audio = null;
let volume = null;
let muted = false;
const playAt = [0, 0];

function make(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  return element;
}

// Stay at the newest line, however it or the list changes in size, unless they have scrolled up.
let following = true;
const follow = () => following && (events.scrollTop = events.scrollHeight);
events.addEventListener("scroll", () => {
  following = events.scrollHeight - events.scrollTop - events.clientHeight < 80;
});
new MutationObserver(follow).observe(events, { childList: true, subtree: true });
new ResizeObserver(follow).observe(events);

function add(className, ...children) {
  const item = make("li", className);
  item.append(...children);
  events.append(item);
  empty.hidden = true;
  return item;
}

function speech(className, speaker, { text, language }) {
  const words = make("span", "", text);
  if (language) words.lang = language;
  add(className, make("span", "speaker", speaker), words).words = text;
}

function setPhone(state, text) {
  phone.dataset.state = state;
  phone.textContent = text;
  listen.hidden = state !== "connected";
}

function notice({ text, payload, language }) {
  const card = add("notice", make("strong", "", "What the notice says"));
  const facts = make("dl");
  for (const [label, value] of [
    ["In short", text],
    ["What it asks for", payload.action_required],
    ["By when", payload.deadline || "It gives no date"],
    ["If you do nothing", payload.if_ignored],
  ]) {
    if (!value) continue;
    const words = make("dd", "", value);
    if (language) words.lang = language;
    facts.append(make("dt", "", label), words);
  }
  card.append(facts);
  for (const [label, words] of [["Words of the notice", payload.original], ["Full translation", payload.translation]]) {
    if (!words) continue;
    const more = make("details");
    more.append(make("summary", "", label), make("p", "", words));
    card.append(more);
  }
}

// Its translation arrives a moment after the words themselves.
function subtitle({ payload }) {
  const lines = [...events.querySelectorAll("li")].reverse();
  const line = lines.find((item) => item.words === payload.of && !item.querySelector(".english"));
  if (!line) return;
  const words = make("span", "english", payload.english);
  words.lang = "en";
  line.append(words);
}

const showForm = (detail) => document.dispatchEvent(new CustomEvent("purti:form", { detail }));

const SHOW = {
  form: ({ payload }) => showForm(payload),
  in_english: subtitle,
  call_started: ({ payload }) => payload.third_party || add("mark", make("span", "", "Call started")),
  call_ended: ({ payload }) => {
    // Purti may have called their phone from this page, or have been asked to forget them.
    if (!payload.third_party) document.dispatchEvent(new Event("purti:remembered"));
    if (payload.third_party) setPhone("idle", `The call to ${place} has ended`);
    else {
      add("mark", make("span", "", "Call ended"));
      showForm({ open: false });
    }
  },
  user_transcript: (event) => speech("you", "You", event),
  agent_transcript: (event) => {
    speech("purti", "Purti", event);
    document.dispatchEvent(new CustomEvent("purti:language", { detail: event.language }));
  },
  third_party_speech: (event) => speech("place", place, event),
  agent_to_third_party: (event) => speech("place purti", `Purti to ${place}`, event),
  tool_call: ({ text, payload }) => {
    const details = payload.private
      ? "details kept private"
      : DETAILS.filter((key) => payload[key] && payload[key] !== "any").slice(0, 3).map((key) => payload[key]).join(", ");
    const row = add("tool", make("span", "", TOOLS[text] || "Working on it"), make("span", "details", details));
    (running[text] ??= []).push(row);
  },
  tool_result: ({ text, payload }) => {
    const row = running[text]?.shift();
    if (payload.latency_ms) row?.append(make("span", "took", `${(payload.latency_ms / 1000).toFixed(1)} s`));
    if (payload.error || payload.ok === false) add("tool failed", make("span", "", "That did not work, so Purti tries another way"));
  },
  held_back: ({ payload }) => add("held-back", make("strong", "", "Safety check"), make("span", "", HELD_BACK[payload.kind])),
  memory_loaded: () => add("tool", make("span", "", "Remembered what you talked about before")),
  outbound_dialing: ({ text, payload }) => {
    place = text || "The place";
    setPhone("calling", `Calling ${place} on ${payload.number}…`);
    add("mark phone-mark", make("span", "", `Purti is phoning ${place}`));
  },
  outbound_connected: () => setPhone("connected", `On the phone with ${place}`),
  outbound_result: ({ text }) => {
    setPhone("idle", `The call to ${place} has ended`);
    add("result", make("strong", "", "What the call found out"), make("span", "", text));
  },
  document_received: () => add("tool", make("span", "", "Reading the notice with Sarvam Document AI")),
  translation: notice,
  emergency_flag: ({ text, payload }) => {
    const card = add("alert", make("strong", "", "Purti noticed a possible emergency"), make("span", "", `“${text}”`));
    if (!payload.alert) return;
    card.append(
      make("strong", "simulated", "SIMULATED ALERT: no real family member was contacted"),
      make("span", "", "In the real product, the family contact would get a message now with these words."),
    );
  },
  system: ({ payload }) => {
    if (!payload.phone_linked) return;
    add("mark", make("span", "", "Your phone call is linked"));
    document.dispatchEvent(new Event("purti:linked"));
  },
};

function hear(data) {
  if (!audio || muted || audio.state !== "running") return;
  const side = new Uint8Array(data)[0];
  const samples = new Int16Array(data, 2);
  if (!samples.length) return;
  const buffer = audio.createBuffer(1, samples.length, PHONE_RATES[side]);
  buffer.copyToChannel(Float32Array.from(samples, (sample) => sample / 0x8000), 0);
  const source = audio.createBufferSource();
  source.buffer = buffer;
  source.connect(volume);
  // Each side has its own place in time. Start again if it falls behind or runs too far ahead.
  const now = audio.currentTime;
  if (playAt[side] < now || playAt[side] > now + 2) playAt[side] = now + 0.15;
  source.start(playAt[side]);
  playAt[side] += buffer.duration;
}

function connect(wait = 1000) {
  const socket = new WebSocket(`${voiceUrl}/ws/panel/${sessionId()}`);
  socket.binaryType = "arraybuffer";
  socket.onopen = () => (wait = 1000);
  socket.onmessage = ({ data }) => {
    if (typeof data !== "string") return hear(data);
    const event = JSON.parse(data);
    SHOW[event.event_type]?.(event);
  };
  socket.onclose = () => setTimeout(() => connect(Math.min(wait * 2, 15000)), wait);
}

listen.addEventListener("click", () => {
  muted = !muted;
  listen.setAttribute("aria-pressed", String(!muted));
  listen.textContent = muted ? "Listen to phone call" : "Mute phone call";
});

// Browsers only play sound after a click, so this is called from one.
export function allowSound() {
  if (!audio) {
    audio = new AudioContext();
    volume = audio.createGain();
    volume.gain.value = PHONE_VOLUME;
    volume.connect(audio.destination);
  }
  audio.resume();
}

export function clearPanel() {
  events.replaceChildren();
  for (const name in running) delete running[name];
  empty.hidden = false;
  showForm({ open: false });
  setPhone("idle", "No phone call at the moment");
}

connect();
