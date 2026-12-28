// Phone calls with Purti: it calls the visitor, or they scan a code and call it.
import { allowSound } from "/panel.js";
import { sessionId, visitorRequest } from "/session.js";

const config = window.PURTI_CONFIG || {};
const apiUrl = (config.PUBLIC_API_URL || "http://localhost:8000").replace(/\/$/, "");

const form = document.getElementById("callback-form");
const numberInput = document.getElementById("phone-number");
const callButton = form.querySelector("button");
const status = document.getElementById("callback-status");
const codeButton = document.getElementById("get-code");
const codeText = document.getElementById("link-code");
const purtiNumber = config.PURTI_PHONE_NUMBER;

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  allowSound();
  callButton.disabled = true;
  status.textContent = "Calling you…";
  try {
    const response = await fetch(`${apiUrl}/api/callback`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        phone: numberInput.value,
        session_id: sessionId(),
        language: document.getElementById("language").value,
      }),
    });
    const answer = await response.json().catch(() => ({}));
    if (response.ok) status.textContent = `Your phone (${answer.number}) should ring in a few seconds.`;
    else status.textContent = typeof answer.detail === "string" ? answer.detail : "Please check the phone number.";
  } catch (error) {
    console.error("Could not ask for a call:", error);
    status.textContent = "Could not reach Purti. Please try again.";
  } finally {
    callButton.disabled = false;
  }
});

codeButton.addEventListener("click", async () => {
  allowSound();
  codeButton.disabled = true;
  try {
    const response = await visitorRequest("/link-code", { method: "POST" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const code = document.createElement("strong");
    code.textContent = (await response.json()).code;
    codeText.replaceChildren("After Purti answers, key in ", code, " on your phone. It works once, for 30 minutes.");
  } catch (error) {
    console.error("Could not get a code:", error);
    codeText.textContent = "That did not work. Please try again.";
  } finally {
    codeButton.disabled = false;
  }
});

document.addEventListener("purti:linked", () => (codeText.textContent = "Your phone call is linked."));

if (purtiNumber) {
  const link = document.getElementById("purti-number");
  link.href = `tel:${purtiNumber}`;
  link.textContent = purtiNumber.replace(/^\+1(\d{3})(\d{3})(\d{4})$/, "+1 $1 $2 $3");
  document.getElementById("qr").src = `${apiUrl}/api/qr`;
  document.getElementById("scan").hidden = false;
}
