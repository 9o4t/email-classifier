"""
web.py — Flask dashboard with the feedback button.

The hackathon README sells "feedback system" but the original code has a
TODO and a placeholder logo link. This is the real thing:

  * GET  /                       — recent decisions table, per-mailbox filter,
                                   "right / wrong / move-to" pills on each row.
  * POST /feedback               — record a feedback row keyed to a decision.
  * GET  /api/feedback.csv       — download joined feedback dataset as CSV.
  * GET  /api/decisions.json     — JSON for the table.
  * GET  /healthz                — Railway health probe.

Auth: HTTP basic via WEB_USER / WEB_PASS env vars. Refuses to serve when
either is empty (fail-closed) so you don't accidentally expose recent
email metadata on a public Railway URL.
"""

from __future__ import annotations

import csv
import io
import os
from functools import wraps

from dotenv import load_dotenv
from flask import Flask, Response, abort, jsonify, render_template_string, request

from classifier import invalidate_cache, list_folders
from lib.storage import Store


load_dotenv()


app = Flask(__name__)
store = Store()


# --- Auth ---------------------------------------------------------------

def _require_basic_auth(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        user = os.getenv("WEB_USER", "")
        pw = os.getenv("WEB_PASS", "")
        if not user or not pw:
            return Response(
                "Web UI is disabled: set WEB_USER and WEB_PASS env vars.",
                status=503,
            )
        a_hdr = request.authorization
        if not a_hdr or a_hdr.username != user or a_hdr.password != pw:
            return Response(
                "Auth required.",
                status=401,
                headers={"WWW-Authenticate": 'Basic realm="email-classifier"'},
            )
        return fn(*a, **kw)
    return wrapper


# --- Routes ---------------------------------------------------------------

@app.get("/healthz")
def healthz():
    return "ok", 200


@app.get("/")
@_require_basic_auth
def index():
    mailbox = request.args.get("mailbox") or None
    limit = int(request.args.get("limit", "100"))
    rows = store.recent_decisions(mailbox=mailbox, limit=limit)
    folders = list_folders(mailbox) if mailbox else list_folders("_default")
    return render_template_string(
        _INDEX_HTML,
        rows=rows,
        mailboxes=_distinct_mailboxes(),
        current_mailbox=mailbox or "",
        folders=folders,
    )


@app.post("/feedback")
@_require_basic_auth
def feedback():
    decision_id = request.form.get("decision_id", "").strip()
    correct_raw = request.form.get("correct", "").strip()
    suggested = request.form.get("suggested", "").strip() or None
    note = request.form.get("note", "").strip() or None
    if not decision_id or correct_raw not in ("1", "0"):
        abort(400, "decision_id and correct=0|1 are required")
    correct = correct_raw == "1"
    if not correct and not suggested:
        abort(400, "wrong-folder feedback must include a suggested folder")
    dec = store.get_decision(decision_id)
    if not dec:
        abort(404, "unknown decision_id")
    fid = store.record_feedback(
        decision_id=decision_id,
        correct=correct,
        suggested=suggested,
        note=note,
    )
    # Hand-off path is: human flagged it wrong → out-of-band, a future
    # process (or you reading the CSV) edits the hierarchy JSON to fix
    # the description. The cache invalidation below means the very next
    # classification picks up any edits without a restart.
    invalidate_cache()
    if request.headers.get("Accept", "").startswith("application/json"):
        return jsonify({"ok": True, "feedback_id": fid})
    return Response(status=303, headers={"Location": request.referrer or "/"})


@app.get("/api/decisions.json")
@_require_basic_auth
def decisions_json():
    mailbox = request.args.get("mailbox") or None
    limit = int(request.args.get("limit", "200"))
    rows = store.recent_decisions(mailbox=mailbox, limit=limit)
    return jsonify([_decision_to_dict(d) for d in rows])


@app.get("/api/feedback.csv")
@_require_basic_auth
def feedback_csv():
    mailbox = request.args.get("mailbox") or None
    rows = store.feedback_export(mailbox=mailbox)
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": 'attachment; filename="feedback.csv"'},
    )


# --- Helpers --------------------------------------------------------------

def _decision_to_dict(d) -> dict:
    return {
        "id": d.id,
        "created_at": d.created_at,
        "mailbox": d.mailbox,
        "sender": d.sender,
        "subject": d.subject,
        "verdict_folder": d.verdict_folder,
        "moved": d.moved,
        "move_error": d.move_error,
    }


def _distinct_mailboxes() -> list[str]:
    # Cheap query — fine for dashboards with O(thousands) of rows.
    seen: list[str] = []
    for d in store.recent_decisions(limit=500):
        if d.mailbox not in seen:
            seen.append(d.mailbox)
    return seen


# --- Template -------------------------------------------------------------

_INDEX_HTML = """\
<!doctype html>
<title>Email Classifier — decisions</title>
<style>
  body { font: 14px/1.4 -apple-system, system-ui, sans-serif; margin: 1.5rem; }
  h1 { font-size: 1.2rem; margin: 0 0 1rem; }
  form.filter { margin-bottom: 1rem; }
  table { border-collapse: collapse; width: 100%; }
  th, td { padding: 6px 8px; border-bottom: 1px solid #eee; vertical-align: top; }
  th { text-align: left; background: #fafafa; }
  tr:hover { background: #fcfcfc; }
  .verdict { font-family: ui-monospace, monospace; font-size: 0.85rem;
             padding: 2px 6px; border-radius: 4px; background: #eef; }
  .moved-no  { color: #b00; }
  .err { color: #b00; font-size: 0.85rem; }
  .pill { display: inline-block; padding: 2px 8px; border-radius: 12px;
          font-size: 0.8rem; cursor: pointer; margin-right: 4px; }
  .pill.right { background: #d4f8d4; color: #060; border: 1px solid #6c6; }
  .pill.wrong { background: #fde0e0; color: #800; border: 1px solid #c66; }
  select { font-size: 0.85rem; padding: 2px 4px; }
  .subj { font-weight: 600; }
  .sender { color: #555; font-size: 0.85rem; }
  .when { color: #777; font-size: 0.8rem; white-space: nowrap; }
</style>

<h1>Recent classifications {% if current_mailbox %}— {{ current_mailbox }}{% endif %}</h1>

<form class="filter" method="get">
  <label>Mailbox:
    <select name="mailbox" onchange="this.form.submit()">
      <option value="">(all)</option>
      {% for m in mailboxes %}
        <option value="{{ m }}" {% if m == current_mailbox %}selected{% endif %}>{{ m }}</option>
      {% endfor %}
    </select>
  </label>
  <label>Show:
    <select name="limit" onchange="this.form.submit()">
      {% for n in [50, 100, 200, 500] %}
        <option value="{{ n }}">{{ n }}</option>
      {% endfor %}
    </select>
  </label>
</form>

<table>
  <thead>
    <tr>
      <th>When</th>
      <th>Mailbox</th>
      <th>Email</th>
      <th>Verdict</th>
      <th>Feedback</th>
    </tr>
  </thead>
  <tbody>
    {% for d in rows %}
    <tr>
      <td class="when">{{ d.created_at[:19].replace('T',' ') }}</td>
      <td>{{ d.mailbox }}</td>
      <td>
        <div class="subj">{{ d.subject or '(no subject)' }}</div>
        <div class="sender">{{ d.sender or '' }}</div>
      </td>
      <td>
        <span class="verdict">{{ d.verdict_folder }}</span>
        {% if not d.moved %}<div class="moved-no">not moved{% if d.move_error %}: <span class="err">{{ d.move_error }}</span>{% endif %}</div>{% endif %}
      </td>
      <td>
        <form method="post" action="/feedback" style="display:inline">
          <input type="hidden" name="decision_id" value="{{ d.id }}">
          <input type="hidden" name="correct" value="1">
          <button class="pill right" type="submit">✓ right folder</button>
        </form>
        <form method="post" action="/feedback" style="display:inline">
          <input type="hidden" name="decision_id" value="{{ d.id }}">
          <input type="hidden" name="correct" value="0">
          <select name="suggested" required>
            <option value="" disabled selected>move to...</option>
            {% for f in folders %}
              <option value="{{ f.id or f.name }}">{{ f.name }}</option>
            {% endfor %}
          </select>
          <button class="pill wrong" type="submit">✗ wrong</button>
        </form>
      </td>
    </tr>
    {% endfor %}
  </tbody>
</table>

<p style="margin-top: 1rem; font-size: 0.85rem; color: #666;">
  <a href="/api/feedback.csv{% if current_mailbox %}?mailbox={{ current_mailbox }}{% endif %}">Download feedback as CSV</a>
  — use this dataset to refine the hierarchy descriptions or as training data.
</p>
"""


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
