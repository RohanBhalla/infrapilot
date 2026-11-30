"""Deleting a sandbox from the chat (plan step 8): "delete my site" finds the user's sandbox and
asks, "yes" deletes it through the same teardown as the card's button, anything else keeps it."""

from __future__ import annotations

import pytest

from infrapilot_assistant.classifier import Classification
from infrapilot_assistant.dialog import _teardown_answer

from test_api import make, new_session
from test_site_upload import SITE

DELETE = Classification("teardown", 0.95, "delete my site")


def say(client, sid, text):
    r = client.post(f"/sessions/{sid}/messages", json={"content": text})
    assert r.status_code == 200, r.text
    return r.json()


def live_site(*queue):
    """A chat whose static site is deployed (the local dry run deploys at once)."""
    client, _, clf = make(None, SITE, *queue)
    sid = new_session(client)
    mid = say(client, sid, "host my site")["message"]["id"]
    rid = client.post("/requests", json={"session_id": sid, "message_id": mid}).json()["id"]
    assert client.post(f"/requests/{rid}/approve").json()["status"] == "deployed"
    return client, sid, rid, clf


def test_delete_my_site_asks_then_yes_tears_it_down():
    client, sid, rid, clf = live_site(DELETE)
    asked = say(client, sid, "delete my site")
    assert asked["type"] == "confirmation" and asked["intent"] == "teardown"
    text = asked["message"]["content"]
    assert text.startswith("Delete your static site at http") or text.startswith("Delete your static site?")
    assert "can't be undone" in text and "Reply **yes**" in text

    calls = clf.calls
    done = say(client, sid, "Yes, delete it.")
    assert done["type"] == "teardown" and "Deleting your sandbox now" in done["message"]["content"]
    assert clf.calls == calls  # "yes" doesn't need the model
    assert client.get(f"/requests/{rid}").json()["status"] == "torn_down"

    again = say(client, sid, "yes")  # nothing is waiting for a yes any more: a plain message
    assert again["type"] == "answer"


def test_no_keeps_it_and_another_message_moves_on():
    client, sid, rid, _ = live_site(DELETE, DELETE)
    say(client, sid, "tear down my sandbox")
    assert "leave your sandbox running" in say(client, sid, "no thanks")["message"]["content"]
    assert client.get(f"/requests/{rid}").json()["status"] == "deployed"

    say(client, sid, "tear down my sandbox")
    other = say(client, sid, "how do I add a custom domain?")  # not an answer: the question is answered
    assert other["type"] == "answer"
    assert say(client, sid, "yes")["type"] == "answer"  # the earlier question no longer counts
    assert client.get(f"/requests/{rid}").json()["status"] == "deployed"


def test_nothing_to_delete():
    client, _, _ = make(None, DELETE)
    sid = new_session(client)
    r = say(client, sid, "delete my site")
    assert r["type"] == "teardown" and "don't have a sandbox running" in r["message"]["content"]


def test_a_sandbox_deleted_in_between_is_reported_not_raised():
    client, sid, rid, _ = live_site(DELETE)
    say(client, sid, "delete my site")
    client.post(f"/requests/{rid}/teardown")  # the card's button (or the janitor) got there first
    assert "already deleted" in say(client, sid, "yes")["message"]["content"]


def test_an_unfinished_task_survives_the_question():
    client, _, clf = make(None, Classification("deploy_lambda", 0.95, "deploy a lambda", {}), DELETE)
    sid = new_session(client)
    assert say(client, sid, "deploy a lambda")["type"] == "clarification"
    say(client, sid, "delete my site")
    clf.queue.append(Classification("deploy_lambda", 0.95, "a url", {"trigger": "function_url"}))
    assert say(client, sid, "a function URL")["type"] == "ready"


@pytest.mark.parametrize("text, answer", [
    ("yes", "confirmed"), ("Y", "confirmed"), ("ok, do it!", "confirmed"), ("yes please", "confirmed"),
    ("go ahead", "confirmed"), ("no", "cancelled"), ("Nope.", "cancelled"), ("keep it", "cancelled"),
    ("don't delete it", "cancelled"), ("yes but first show me the logs", None),
    ("no, make a lambda instead", None), ("what will it delete?", None),
])
def test_yes_and_no_answers(text, answer):
    assert _teardown_answer(text) == answer
