"""Tell people when someone else adds a job to the queue.

Each person can set up Pushover and/or a webhook on the Settings page. A
notification goes only to people other than the one who queued the job.
Messages are sent in the background with a short timeout, so a slow or dead
notification service never delays or breaks adding a job.
"""
import json
import threading
import urllib.error
import urllib.parse
import urllib.request

from flask import current_app, request, url_for

from .db import get_db, utcnow

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
TIMEOUT = 5

# Tests swap this for an opener that talks to local fake servers directly.
_opener = urllib.request.build_opener()


def valid_webhook_url(url):
    return url.lower().startswith(("http://", "https://")) and len(url) <= 500


def describe(job):
    """'3 × Benchy – b.stl (PETG · Red)'."""
    text = f"{job['quantity']} × {job['item_name']}"
    if job["file_name"]:
        text += f" – {job['file_name']}"
    color = " · ".join(p for p in (job["filament_material"], job["filament_name"]) if p)
    return f"{text} ({color})" if color else text


def base_url():
    from .settings import get_setting

    configured = get_setting("PUBLIC_URL").strip().rstrip("/")
    return configured or request.url_root.rstrip("/")


def _post(req):
    """Send a prepared request. Returns (ok, short reason without secrets)."""
    try:
        with _opener.open(req, timeout=TIMEOUT) as resp:
            body = resp.read(4096)
            return 200 <= resp.status < 300, body
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}".encode()
    except Exception as exc:  # timeout, refused, bad address...
        return False, exc.__class__.__name__.encode()


def send_pushover(user_key, token, title, message, link, link_title):
    api = current_app.config.get("PUSHOVER_API_URL", PUSHOVER_URL)
    data = {"token": token, "user": user_key, "title": title[:250], "message": message[:1000]}
    if link:
        data.update(url=link[:500], url_title=link_title[:100])
    req = urllib.request.Request(api, data=urllib.parse.urlencode(data).encode())
    ok, detail = _post(req)
    if ok:
        try:
            ok = json.loads(detail).get("status") == 1
        except ValueError:
            ok = False
    return ok, "sent" if ok else f"Pushover refused it ({detail.decode(errors='replace')[:40]})"


def send_webhook(url, payload):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "PrintManager"},
    )
    ok, detail = _post(req)
    return ok, "sent" if ok else f"webhook failed ({detail.decode(errors='replace')[:40]})"


def deliver(row, title, message, link, payload):
    """Send to every channel set up in this notify_settings row.
    Returns a list of (channel, ok, text)."""
    results = []
    if row["pushover_user"] and row["pushover_token"]:
        ok, text = send_pushover(
            row["pushover_user"], row["pushover_token"], title, message, link, "Open in Print Manager"
        )
        results.append(("Pushover", ok, text))
    if row["webhook_url"]:
        ok, text = send_webhook(row["webhook_url"], payload)
        results.append(("Webhook", ok, text))
    return results


def record(user_id, results):
    if not results:
        return
    failed = [f"{name}: {text}" for name, ok, text in results if not ok]
    status = "; ".join(failed) if failed else "sent"
    db = get_db()
    db.execute(
        "UPDATE notify_settings SET last_status = ?, last_at = ? WHERE user_id = ?",
        (status[:200], utcnow(), user_id),
    )
    db.commit()


def notify_queued(job_id, actor):
    """Call after a job is added. Notifies everyone set up except the actor."""
    db = get_db()
    job = db.execute(
        "SELECT j.*, i.name AS item_name FROM print_jobs j JOIN items i ON i.id = j.item_id"
        " WHERE j.id = ?",
        (job_id,),
    ).fetchone()
    recipients = db.execute(
        "SELECT * FROM notify_settings WHERE user_id != ?"
        " AND ((pushover_user != '' AND pushover_token != '') OR webhook_url != '')",
        (actor["id"],),
    ).fetchall()
    if job is None or not recipients:
        return
    link = base_url() + url_for("inventory.item_detail", item_id=job["item_id"])
    message = f"{actor['username'].title()} queued {describe(job)}"
    payload = {
        "event": "queued",
        "job_id": job["id"],
        "item_id": job["item_id"],
        "item": job["item_name"],
        "part": job["file_name"],
        "quantity": job["quantity"],
        "color": {
            "name": job["filament_name"],
            "material": job["filament_material"],
            "hex": job["filament_color"],
        },
        "notes": job["notes"],
        "queued_by": actor["username"],
        "message": message,
        "url": link,
    }
    app = current_app._get_current_object()
    rows = [dict(r) for r in recipients]

    def work():
        with app.app_context():
            for row in rows:
                try:
                    record(row["user_id"], deliver(row, "Added to the print queue", message, link, payload))
                except Exception:  # never let a notification problem escape
                    app.logger.exception("notification failed")

    if app.config.get("TESTING"):
        work()  # tests check the result straight away
    else:
        threading.Thread(target=work, daemon=True).start()
