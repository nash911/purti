# Purti

**[purti.tech](https://purti.tech)**: a voice-first AI agent that helps Indian senior citizens get everyday tasks done, just by talking.

Built for the Sarvam Year-End Hackathon 2026, "Stop Procrastinating" track.

Official notices, clinic calls and travel checks get put off because apps and English forms are exhausting. Purti takes a spoken request in Kannada, Hindi, Indian English or a mix of them, then explains the notice, looks up the answer or makes the phone call.

**[Watch the demo video](https://www.purti.tech/purti-demo.mp4)** (2:45): real calls with the waits cut out.

## Try it

Open **[www.purti.tech](https://www.purti.tech)** on a laptop, ideally with headphones. There is nothing to install and no account to create.

1. **Talk:** choose a language and press **Call the agent**. Try "Will it rain in Mysuru tomorrow?", then carry on in Kannada or Hindi.
2. **Fill in a form:** during a call, press one of the **Try sample** buttons and say "Help me fill this in." Purti goes through it box by box, and the page shows where you are. You can also upload a letter and ask "What does this want from me, and by when?"
3. **Have it phone someone:** say "My mixer is broken. Please phone a repair shop." You can follow and hear that call in the live view.
4. **Use your phone:** scan the QR code, or enter your number under **Call me**. The QR code calls a US number, so international charges apply.
5. **Start over:** say "forget me", or press **Forget Me**.

**In this demo, every call to a shop, clinic or office goes to the developer, who plays the person there.** This works from 12 noon to midnight, Indian time. Everything else works at any hour. All calls are recorded, so please use made-up details.

## How it is built

```mermaid
flowchart LR
    browser([Browser]) <--> pipeline
    phone([Phone]) <--> twilio[Twilio] <--> pipeline
    subgraph worker ["voice-worker: Pipecat"]
        pipeline["Saaras → Sarvam 105B → Bulbul"]
        pipeline <--> checks["Checks and form guide<br>Sarvam Prism and 105B"]
        pipeline <--> tools[Tools]
    end
    tools --> web["Web search, maps, weather,<br>trains, cricket, schemes"]
    tools -- "phone a place<br>(no number given)" --> api["api: FastAPI"]
    page(["Page: notices, Call me"]) --> api
    api --> twilio
    worker <--> db[(Supabase)]
    api <--> db
    worker -- live view --> page
```

| Folder | What it is |
|---|---|
| `backend/` | `api` service: FastAPI endpoints and webhooks |
| `voice_worker/` | `voice-worker` service: the voice agent, orchestrated by Pipecat |
| `frontend/` | `frontend` service: a static site with no build step |
| `packages/shared/` | Settings, models and database access used by both Python services |
| `db/` | `schema.sql` is the full current schema. `migrations/` updates existing databases |
| `deployment/` | Railway setup and the variables each service needs |

**Sarvam AI:**

| Product | Used for |
|---|---|
| Saaras (`saaras:v4`) | Recognising speech live |
| Sarvam 105B (`sarvam-105b`, through LiteLLM) | Deciding what to say and which tools to use |
| Sarvam 105B Conversations (`sarvam-105b-conversations`) | Structured answers, and the backup for the main model |
| Sarvam Prism (`sarvam-prism`) | Quick decisions during a call, such as whether a name is one or a form's box is done |
| Gemma 4, hosted by Sarvam (`sarvam/gemma4`) | Splitting a paper form into its boxes, and working out amounts |
| Bulbul (`bulbul:v4-flash`) | Speaking, with one voice in all three languages |
| Sarvam Translate (`sarvam-translate:v1`) | Translating official notices |
| Document AI (Parse) | Reading PDFs and photos of notices |

Browser and phone calls run through the same pipeline: caller → Saaras → Sarvam 105B → Bulbul → caller. Purti follows the caller between Kannada, Hindi and English during a call, waits through pauses, and stops when interrupted.

**Quick, but not hasty** (`voice_worker/worker/turns.py`). A long silence after every sentence would make Purti slow, and a short one would cut off elders who pause to think:

- **Pauses:** a small local model listens to how a sentence ends. Purti waits 1 second after one that sounds finished, and 2 after one that does not.
- **Early replies:** Purti prepares its reply during the pause, and drops it if the caller carries on.
- **First words:** Purti's greeting is synthesised when the worker starts and played as soon as a line opens, in either direction. The database and speech services connect behind it (`voice_worker/worker/opening.py`).
- **Names:** Sarvam Prism, a small decision model, checks in under a second that a given name can be one. Trial words and insults, however they are spelt, are taken out before they reach the conversation, the live view or the database, and Purti asks for the name instead.
- **Whose words:** A microphone also hears other people, the television and Purti itself. Words as loud as the caller always pass, at once. Fainter ones, and the first of a call, are checked for whether they were meant for Purti, and its own echo is removed (`voice_worker/worker/attention.py`).
- **Numbers:** Bulbul v4 drops round tens after a hundred when it reads digits in Kannada (650 is spoken as "six hundred"), so `voice_worker/worker/numbers.py` writes those out as words for the voice.
- **Language:** a quick check notices when the caller changes language, and tells Saaras which one to listen for. This is more accurate than automatic detection, which often took short Kannada and Hindi sentences for English.
- **Thinking:** the model reasons at length only while nobody is waiting, such as after a phone call has ended.
- **Interruptions:** words stop Purti, but a cough or a "hmm" does not.

**There is no list of supported tasks.** The agent gets principles (`voice_worker/worker/prompts/`) and a few general tools (`voice_worker/worker/tools/`) that it combines as needed. Some rules are enforced in code, not left to the model:

- **It cannot choose whom to dial.** Its phone tool takes no number, and the api only calls `WOZ_THIRD_PARTY_NUMBER`: a person who plays the clinic, shop or helpline in the demo. This works from 12 noon to midnight, Indian time. While `DEMO` is `true`, the page says so, and Purti tells callers before the first such call.
- **It phones only businesses and offices.** It says so when asked to call a private person or a number someone gives it.
- **It asks before remembering health details.** Saving them is refused unless Purti has asked a question and the caller has answered.
- **Recordings are private.** All calls are recorded while `RECORD_CALLS` is on, and the page says so. That includes the calls Purti makes, which only reach the developer in this version. Callers with a hidden number are not recorded. "Forget Me" deletes recordings too.
- **Memories stay private.** Each browser has its own memory, which starts empty. Purti uses the name typed on the page, or asks for it, and callers with a hidden number are never remembered. Saying "forget me", or pressing the "Forget Me" button, deletes everything saved, including past transcripts, phone numbers and the places Purti phoned. A caller is known by their phone number, and the button includes phones that were linked to the page with its code. Only the times and languages of the calls stay, no longer linked to anyone. `forget_requests` counts how often this happens, without saying who asked. Twilio keeps its own call logs.

**Notices can be shared on the page,** as a file, a link or one of three samples, which are blank forms that the public can download. This stands in for the email inbox that the real product would connect to. Purti says what the notice asks for, by when, and what happens otherwise. During a call it brings up the notice by itself and answers questions about it from its full text, tells filled-in boxes from empty ones, and knows when one is still being read. Links can only lead to public addresses, never into our own network (`voice_worker/worker/web_pages.py`).

**Purti helps to fill in a paper form, one box at a time.** The form is first split into its boxes (`packages/shared/purti_shared/forms.py`). During the call, code keeps the place and Sarvam Prism decides when a box is done or another one is asked about (`voice_worker/worker/form_filling.py`), so Purti only ever sees the box they are at. It asks instead of assuming, for example about their nationality or why they travel. If they give an amount in rupees and the form counts in another currency, code converts it at the [rate of the day](https://github.com/fawazahmed0/exchange-api) and finds the right tick box (`voice_worker/worker/amounts.py`).

**The live view** (`voice_worker/worker/panel.py`) shows each visitor their own conversation, what Purti looks up, and both sides of its phone calls, which they can also hear.

**Three ways to talk:** the button on the page, "Call me", or a QR code that opens the phone's calling app. Someone who calls from the QR code can key in a code from the page to see that call there too (`voice_worker/worker/link_codes.py`).

- **One conversation at a time:** picking up a call from Purti ends that visitor's browser call, and the page starts no browser call while they are on the phone.
- **"Call me" is separate from the agent** (`backend/app/routers/callback.py`). Only the page can use it, for ordinary numbers in the countries in `CALLBACK_ALLOWED_COUNTRY_CODES`, and only a few times an hour for each visitor, number and network address.
- **Emergencies:** if someone sounds in danger, Purti stays calm and points them to 112. The family alert is only simulated: it appears in the live view, and on a phone call it is also sent as a text message to the caller's own number. No family member is ever contacted.

**Purti works on two calls at once.** While it is on the phone with a clinic or shop, it can put them on hold, ask the caller something, and carry on with the same call. They hold for as long as the caller is taking part. If an answer comes too late, Purti phones the place back.

- **Shared context:** each call to a place starts with the caller's conversation so far and any earlier calls to the same place, including the language spoken there.
- **A task list** (`voice_worker/worker/tasks.py`) keeps every request, condition and order ("only if…") in view during long calls, so that Purti goes on to the next step by itself.

**Purti gets a second look at its own work** (`voice_worker/worker/checks.py`). A busy agent overlooks its own mistakes, so a small separate request answers one narrow question, and code acts on the answer:

- **After a search:** is each page really about what the caller asked for? Others are left out. If only the spelling or the road differs, Purti asks whether that is the place they mean, because names are easily misheard. If the quick search is not enough, a more thorough one follows.
- **Before phoning, or telling a place something:** Purti has to quote the caller's own words, and code checks that they were really said on this call. So an old wish does not lead to a call, and an old joke does not reach a clinic as a fact.
- **Before phoning a place:** what will the person who answers ask for? Whatever is not known yet, Purti asks the caller in one go, so that the place does not have to wait.
- **On the phone with a place:** Purti can only speak through a tool, so code sees every sentence first. It stops a phone number that nobody gave, a price or condition the caller has not accepted, a promise that the caller will come to the phone, and any PIN, OTP, card or Aadhaar number. Sarvam 105B and Sarvam Prism check each sentence side by side, and either can stop it. The live view then shows why, but not the words.
- **When money is to be sent:** Purti first finds out who it is for and why, because scams arrive as a hurried wish.
- **After each reply:** did Purti say it is doing something without doing it, or give a time, distance or price that no source contains? Then it is told to act, or to check and correct itself. And if both have said goodbye but the line is still open, code ends the call.
- **Before looking up a place:** did the caller really name it, or is it a person's name or a guess? Then Purti asks.
- **Before hanging up on a place:** is a question still open, or did they give a time, date or amount that cannot exist? Then Purti clears it up first, or tells the caller that it is uncertain.

Both calls share one process, so run a single `voice-worker` instance.

**If the database goes down,** calls carry on. Recent data is read from memory, and writes are queued and replayed once it is back.

## Known limits

- **It is slower than a person.** In nine replies on three simultaneous scripted calls (29 December), it answered 1.6 to 3.0 seconds after the caller stopped speaking, typically 2.1. About one second of that is on purpose, so that it does not cut people off. Answers that need a search take longer, and Purti says that it is checking.
- **The first reply after a change of language** is often still in the old one.
- **Forms:** Purti says what to write, but does not fill in the file. Handwriting and unusual layouts can be misread.
- **Calls to places** are played by the developer, and family alerts are simulated, as described above.
- **Not yet built:** reading letters from a real email inbox or WhatsApp. Sharing them on the page stands in for that.

## Run it locally

You need Python 3.12 and [Poetry](https://python-poetry.org).

```bash
poetry install
cp .env.example .env    # then fill in the values you have
```

Start each service in its own terminal:

```bash
poetry run uvicorn app.main:app --reload --port 8000        # api
poetry run uvicorn worker.main:app --reload --port 8001     # voice worker
PUBLIC_API_URL=http://localhost:8000 python3 frontend/server.py    # website
```

Open http://localhost:8080 and choose **Call the agent**. Calls need `SARVAM_API_KEY`. Everything else starts without any keys, and `/health` on the api then reports `"db": "error"`.

Two scripts test the real thing, using your Sarvam credits:

```bash
poetry run python scripts/smoke_sarvam.py      # every Sarvam model works with your key
poetry run python scripts/simulate_call.py     # a scripted call; add --phone or --barge-in
```

## Set up the database

Create a Supabase project, then set up the whole schema in one go:

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f db/schema.sql
```

You can also paste `db/schema.sql` into the Supabase SQL editor. To update an existing database, run `scripts/migrate.sh`, which needs `DATABASE_URL` to be set.

Row-level security is on for every table with no public policies, so only the server-side key can read data.

## Set up web search

Get a key from [Exa](https://exa.ai) and set `EXA_API_KEY`. A [Tavily](https://tavily.com) key in `SEARCH_API_KEY` is the backup for when Exa fails or runs out of credits. Without one, Purti offers to phone the place instead.

## Set up phone calls

Buy a Twilio number with voice, set `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and `INTERNAL_API_TOKEN`, then point the number at your deployed api (both with HTTP POST):

- **A call comes in:** `https://<your api>/telephony/inbound`
- **Call status changes:** `https://<your api>/telephony/status`

To let Purti phone places, also set `PURTI_PHONE_NUMBER` (your Twilio number) and `WOZ_THIRD_PARTY_NUMBER`.

`PUBLIC_API_URL` must match that address exactly, because Twilio's signature covers it.

## Test

```bash
poetry run pytest
poetry run ruff check . && poetry run ruff format --check .
scripts/check_schema.sh    # schema.sql matches the migrations; needs Docker
```

## Deploy

Each service has a `Dockerfile` and a `railway.toml`. See [deployment/README.md](deployment/README.md).
