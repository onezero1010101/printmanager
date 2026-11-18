from printmanager.db import get_db
from test_app import make_item

KEY = "u" * 30
TOKEN = "a" * 30


def setup_notify(session, **fields):
    data = {"pushover_user": "", "pushover_token": "", "webhook_url": "", "public_url": ""}
    data.update(fields)
    return session.post("/settings/notifications", data=data)


def row(app, username):
    with app.app_context():
        return get_db().execute(
            "SELECT n.* FROM notify_settings n JOIN users u ON u.id = n.user_id WHERE u.username = ?",
            (username,),
        ).fetchone()


def test_other_person_queues_and_i_get_pushover_and_webhook(auth, bob, app, notify_server):
    setup_notify(auth, pushover_user=KEY, pushover_token=TOKEN, webhook_url=notify_server.webhook_url,
                 public_url="http://printers.lan:8000")
    item = make_item(bob, "Benchy")
    bob.post(f"/items/{item}/queue", data={"quantity": "3"})

    by_path = {p: (body, headers) for p, body, headers in notify_server.requests}
    push, _ = by_path["/pushover"]
    assert push["user"] == [KEY] and push["token"] == [TOKEN]
    assert push["message"] == ["Bob queued 3 × Benchy"]
    assert push["url"] == [f"http://printers.lan:8000/items/{item}"]
    hook, headers = by_path["/hook"]
    assert hook["event"] == "queued" and hook["item"] == "Benchy" and hook["quantity"] == 3
    assert hook["queued_by"] == "bob" and hook["url"].endswith(f"/items/{item}")
    assert headers["Content-Type"] == "application/json"
    assert row(app, "alice")["last_status"] == "sent"


def test_message_includes_part_and_color(auth, bob, app, notify_server, spoolman_server):
    from test_spoolman import configure, item_with_files, file_id
    configure(auth, spoolman_server.url, "Tim")
    setup_notify(auth, webhook_url=notify_server.webhook_url)
    item = item_with_files(bob, "a.stl", "b.stl")
    bob.post(f"/items/{item}/queue", data={"quantity": "2", "file_id": str(file_id(app, item, "b.stl")),
                                           "filament": "5"})
    hook = notify_server.requests[0][1]
    assert hook["message"] == "Bob queued 2 × Multi – b.stl (PETG · Red)"
    assert hook["color"] == {"name": "Red", "material": "PETG", "hex": "ff0000"}
    assert hook["part"] == "b.stl"


def test_you_are_not_notified_about_your_own_additions(auth, bob, app, notify_server):
    setup_notify(auth, webhook_url=notify_server.webhook_url)
    item = make_item(auth)
    auth.post(f"/items/{item}/queue", data={"quantity": "1"})
    assert notify_server.requests == []


def test_only_people_who_set_it_up_are_notified(auth, bob, app, notify_server):
    setup_notify(bob, webhook_url=notify_server.webhook_url)   # bob set it up, alice did not
    item = make_item(auth)
    auth.post(f"/items/{item}/queue", data={"quantity": "1"})
    assert len(notify_server.requests) == 1                    # alice's addition notified bob
    bob.post(f"/items/{item}/queue", data={"quantity": "1"})
    assert len(notify_server.requests) == 1                    # bob's own addition: nobody to tell


def test_print_again_also_notifies(auth, bob, app, notify_server):
    setup_notify(auth, webhook_url=notify_server.webhook_url)
    item = make_item(bob)
    bob.post(f"/items/{item}/queue", data={"quantity": "1"})
    bob.post("/jobs/1/complete_pickup")
    bob.post("/jobs/1/again", data={"quantity": "4"})
    assert [r[1]["quantity"] for r in notify_server.requests] == [1, 4]


def test_failed_notification_does_not_break_queueing(auth, bob, app, notify_server):
    setup_notify(auth, pushover_user=KEY, pushover_token=TOKEN)
    notify_server.fail_with = 500
    item = make_item(bob)
    resp = bob.post(f"/items/{item}/queue", data={"quantity": "1"}, follow_redirects=True)
    assert b"Added 1 x" in resp.data and b"Traceback" not in resp.data
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM print_jobs").fetchone()[0] == 1
    status = row(app, "alice")["last_status"]
    assert status.startswith("Pushover") and "HTTP 500" in status and TOKEN not in status
    assert "HTTP 500" in auth.get("/settings").data.decode()    # the Settings page shows what went wrong


def test_unreachable_server_is_recorded_not_raised(auth, bob, app, notify_server):
    setup_notify(auth, webhook_url="http://127.0.0.1:9/hook")
    item = make_item(bob)
    resp = bob.post(f"/items/{item}/queue", data={"quantity": "1"})
    assert resp.status_code == 302
    assert row(app, "alice")["last_status"].startswith("Webhook")


def test_send_test_button(auth, app, notify_server):
    resp = auth.post("/settings/notifications/test", follow_redirects=True)
    assert b"Save a Pushover key or a webhook" in resp.data
    setup_notify(auth, webhook_url=notify_server.webhook_url, pushover_user=KEY, pushover_token=TOKEN)
    resp = auth.post("/settings/notifications/test", follow_redirects=True)
    assert resp.data.count(b"test sent") == 2
    assert {p for p, _, _ in notify_server.requests} == {"/pushover", "/hook"}
    assert [b["event"] for p, b, _ in notify_server.requests if p == "/hook"] == ["test"]


def test_settings_validation_and_secret_handling(auth, app):
    for bad in (dict(pushover_user=KEY), dict(pushover_token=TOKEN), dict(pushover_user="x!", pushover_token="y"),
                dict(webhook_url="ftp://x"), dict(webhook_url="javascript:alert(1)"), dict(public_url="nope")):
        setup_notify(auth, **bad)
        assert row(app, "alice") is None
    setup_notify(auth, pushover_user=KEY, pushover_token=TOKEN)
    page = auth.get("/settings").data.decode()
    assert TOKEN not in page and KEY in page and "leave blank to keep it" in page   # token never shown again
    setup_notify(auth, pushover_user=KEY)                                           # blank token keeps the saved one
    assert row(app, "alice")["pushover_token"] == TOKEN
    setup_notify(auth, pushover_user=KEY, pushover_token=TOKEN, remove_pushover="1")
    assert row(app, "alice")["pushover_user"] == "" and row(app, "alice")["pushover_token"] == ""


def test_each_person_has_their_own_settings(auth, bob, app, notify_server):
    setup_notify(auth, webhook_url=notify_server.webhook_url + "?me=alice")
    setup_notify(bob, webhook_url=notify_server.webhook_url + "?me=bob")
    assert row(app, "alice")["webhook_url"].endswith("alice") and row(app, "bob")["webhook_url"].endswith("bob")
    assert b"?me=bob" not in auth.get("/settings").data


def test_link_falls_back_to_the_request_address(auth, bob, app, notify_server):
    setup_notify(auth, webhook_url=notify_server.webhook_url)
    item = make_item(bob)
    bob.post(f"/items/{item}/queue", data={"quantity": "1"})
    assert notify_server.requests[0][1]["url"] == f"http://localhost/items/{item}"
