# email-classifier (folder-routing fork)

Fork of [shxntanu/email-classifier](https://github.com/shxntanu/email-classifier) (Barclays Hack-O-Hire 2024 winner). The original routes one inbox **to many people**; this fork routes one inbox **into many folders** for one person — the classifier output is a folder name, the apply step is an IMAP MOVE.

Same architecture (BM25 retrieval over a JSON taxonomy + LLM picks the right leaf), same per-mailbox-by-JSON "training," with a working feedback button (the original had it TODO'd).

---

## What's different from the upstream

| Concern | Upstream | This fork |
| --- | --- | --- |
| Goal | Route email to a person/team | Sort email into a folder |
| Apply step | SMTP forward to resolved address | IMAP MOVE to resolved folder |
| Taxonomy | One global org chart `data/rag.json` | **Per-mailbox** `data/hierarchies/<mailbox>.json` |
| LLM client | Ollama-only | Any OpenAI-compatible endpoint (Ollama, OpenAI, OpenRouter, vLLM…) |
| UI | Streamlit, one-mailbox, single shot | Long-running daemon + Flask dashboard, many mailboxes |
| Feedback | TODO comment | Working "right / wrong → move to X" button + CSV export |
| Distributed queue | Celery + RabbitMQ | Removed for v1 — bring it back when one poller can't keep up |
| Deploy | Local | Railway-ready (one Docker service + a Volume) |

## How it works

```
                  ┌────────────────────────────────────────────────┐
                  │  poller.py  (loops every POLL_INTERVAL_SEC)    │
                  │                                                │
   IMAP INBOX ──► │  for each mailbox:                             │
                  │    fetch UNSEEN                                │
                  │    classify(mailbox, sender, subject, body) ──►│──► classifier.py
                  │    move_message(uid, → verdict_folder) ───────►│──► lib/imap_apply.py
                  │    store.insert_decision(...) ────────────────►│──► lib/storage.py (SQLite)
                  └────────────────────────────────────────────────┘
                                                                       ▲
                  ┌────────────────────────────────────────────────┐   │
                  │  web.py  (Flask, gunicorn)                     │───┘  reads decisions
                  │   GET  /                                       │      writes feedback
                  │   POST /feedback                               │
                  │   GET  /api/feedback.csv                       │
                  └────────────────────────────────────────────────┘
```

The classifier loads `data/hierarchies/<sanitized_mailbox>.json` (or `_default.json` if you haven't customized that mailbox yet). Each leaf node is a destination folder with a description; the BM25 retriever ranks them against the inbound email, and the LLM picks the top one and returns the leaf id verbatim. That id is the folder name the apply step moves the message into.

## Train a mailbox without retraining a model

This is the part you wanted. Each mailbox gets its own folder taxonomy file. To "train" a mailbox, edit JSON:

```bash
# Copy the default and rename to the sanitized mailbox.
# Sanitization: lowercase, replace any non-alphanumeric run with _, strip _.
# Example: dave@9o4t.com → dave_9o4t_com
cp src/data/hierarchies/_default.json src/data/hierarchies/dave_9o4t_com.json
```

Then edit the file. Two things matter to the classifier:

- **`name`** — the IMAP folder display name. Whatever you put here is the literal folder created in the inbox.
- **`description`** — the BM25 + LLM context that decides whether emails land here. Make it long, specific, and full of the words real emails for this folder contain.

You don't need to restart the poller after editing. The next classification picks up the new file. (And the cache invalidates on every feedback submission, so the loop tightens itself.)

### Shared vs. individual mailboxes

- For a shared mailbox like `quotes@9o4t.com`, you'd want fewer, broader folders (`new-quote`, `customer-reply`, `vendor-update`, `internal-cc`).
- For an executive personal mailbox, you'd keep the priority-tier scheme already seeded in `_default.json`.

Both live as their own JSON file. No code change to add a mailbox — drop a row into `MAILBOXES` and (optionally) drop a JSON into `data/hierarchies/`.

## The feedback loop

Every classification writes a row to SQLite. The dashboard at `/` shows recent classifications with two pills on each row:

- **✓ right folder** — records a positive feedback row.
- **✗ wrong** — opens a dropdown of available folders, you pick the right one, it records a negative feedback row with the suggested folder.

Both go into the `feedback` table. The web UI exports a joined view at `/api/feedback.csv` — sender, subject, body preview, the model's choice, the human's correct answer. That CSV is your refinement dataset:

- Read it and you'll spot patterns — emails that the description language doesn't capture. Edit those descriptions.
- Later, when you outgrow descriptions-as-prompt, use this same CSV as a fine-tune dataset.

The original repo claimed this feature; the actual code has `# TODO: Add a section for feedback`. This fork ships it.

## Run locally

Prereqs: Python 3.11+, an LLM endpoint (Ollama works for $0; OpenAI's `gpt-4o-mini` costs pennies/mailbox/day).

```bash
git clone https://github.com/9o4t/email-classifier
cd email-classifier
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env: MAILBOXES, LLM_*, WEB_USER, WEB_PASS
mkdir -p /data

# Terminal 1 — the poller
python -m src.poller

# Terminal 2 — the web UI
python -m src.web
# Open http://localhost:8000 (basic-auth with WEB_USER / WEB_PASS)
```

On Windows replace `/data` with a writable path and set `FEEDBACK_DB_PATH` in `.env`.

## Deploy on Railway

1. Push this repo to GitHub (already done — [9o4t/email-classifier](https://github.com/9o4t/email-classifier), branch `folder-classifier-railway`).
2. In Railway, **New Project → Deploy from GitHub repo → 9o4t/email-classifier**. Select branch `folder-classifier-railway`. Railway will detect `Dockerfile` and `railway.json`.
3. Add a **Volume** mounted at `/data` (any size; 1 GB is plenty for SQLite + decisions). This is what survives redeploys.
4. Set the env vars (see `.env.example`):
   - `MAILBOXES` — your `email|profile|server|port|app_password` rows.
   - `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` — pick a provider.
   - `WEB_USER`, `WEB_PASS` — dashboard credentials.
5. Deploy. Railway gives you a `*.up.railway.app` URL — visit it with basic-auth.
6. Health probe (`/healthz`) is wired up; restarts on failure.

### Microsoft 365 IMAP gotchas

- IMAP must be enabled tenant-wide *and* on the user mailbox. Some Office 365 tenants disable basic-auth IMAP — admin needs to allow it, or you go OAuth (more code).
- Generate an **app password** (Microsoft account → Security → App passwords). Requires MFA on the account.
- Server is `outlook.office365.com:993`. Username is the full email address.

### Gmail / Workspace

- App password from <https://myaccount.google.com/apppasswords> (requires 2FA on).
- Server `imap.gmail.com:993`.

### LLM choice

- **Cheapest cloud**: OpenAI `gpt-4o-mini` or OpenRouter routing to Haiku/Gemini-flash.
- **Free / private**: deploy Ollama as a second Railway service with a GPU-equipped provider, or self-host on a home box and tunnel.
- **Per-mailbox model overrides** aren't in v1 — same model for every mailbox. Add per-mailbox config to `LLMConfig.from_env` when you need it.

## Layout

```
src/
  classifier.py         RAG-over-JSON + OpenAI-compatible LLM
  poller.py             multi-mailbox IMAP daemon
  web.py                Flask UI + feedback endpoints
  lib/
    imap_apply.py       MOVE / COPY+EXPUNGE folder applier
    storage.py          SQLite decisions + feedback
    info.py             upstream — email body parsing
    summarize.py        upstream — kept; not wired into v1 yet
    forward.py          upstream — kept for reference; superseded by imap_apply.py
    celery.py           upstream — kept for reference; not used in v1
  data/
    hierarchies/
      _default.json     executive 5-rule taxonomy (seed for personal mailboxes)
      <mailbox>.json    per-mailbox override (you create these)
    prompts/
      <mailbox>.md      optional per-mailbox system-prompt override (you create these)
Dockerfile
entrypoint.sh
railway.json
requirements.txt
.env.example
```

## Roadmap (worth doing once v1 is live)

- **Celery + RabbitMQ fan-out** (already in the upstream code — re-wire when one process can't keep up).
- **Per-mailbox LLM choice** so a quotes inbox can run on a tiny local model while an exec inbox runs Claude.
- **Summary header** — upstream's `summarize.py` already exists; surface it as a tooltip in the dashboard.
- **Hierarchical folders** — the JSON shape already supports nested children; the applier just needs to map `Parent/Child` into an IMAP folder hierarchy.

## License

MIT — same as the upstream. See [LICENSE](LICENSE).
