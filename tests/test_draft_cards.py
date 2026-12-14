"""Behaviour tests for the store, the agent tools and the backend routes.

Run from the repo root with Hermes's Python:  python -m pytest tests -q
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_package():
    """Import the plugin as a package named ``draft_cards`` (the way Hermes namespaces it)."""
    spec = importlib.util.spec_from_file_location("draft_cards", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["draft_cards"] = module
    spec.loader.exec_module(module)
    return module


pkg = _load_package()
store_mod = sys.modules["draft_cards.store"]
tools_mod = sys.modules["draft_cards.tools"]


@pytest.fixture(autouse=True)
def _no_event_bridge(monkeypatch):
    """The live desktop event bridge is Hermes's; tests only check that a notify happens."""
    calls = []
    monkeypatch.setattr(tools_mod, "_notify", calls.append)
    return calls


@pytest.fixture()
def store(tmp_path):
    db = tmp_path / "drafts.db"
    clock = iter(range(1_000, 10_000))
    return store_mod.DraftStore(connect=lambda: sqlite3.connect(db), clock=lambda: float(next(clock)))


def _email(**over):
    base = {"to": "Sarah Chen <sarah@example.com>", "subject": "Moving Friday's review", "body": "Hi Sarah,\n\nCan we move it?\n\nThanks, Matt"}
    base.update(over)
    return base


def test_create_assigns_card_one_and_normalises(store):
    rec = store.create(kind="email", fields=_email(cc="a@x.com; b@x.com, a@x.com"), session_id="s1")
    assert store_mod.DraftStore.valid_id(rec["id"])
    assert rec["status"] == "draft" and rec["latest_version"] == 1 and rec["latest_card"] == 1
    fields = rec["versions"][0]["fields"]
    assert fields["to"] == ["Sarah Chen <sarah@example.com>"]
    assert fields["cc"] == ["a@x.com", "b@x.com"]  # split + deduped


def test_quoted_display_names_are_not_split():
    assert store_mod.split_recipients('"Chen, Sarah" <sarah@x.com>, bob@x.com') == ['"Chen, Sarah" <sarah@x.com>', "bob@x.com"]


def test_message_kind_drops_email_only_fields(store):
    rec = store.create(kind="message", fields={"to": "#design", "subject": "ignored", "cc": "x@y.z", "body": "Ship it"})
    f = rec["versions"][0]["fields"]
    assert f["subject"] == "" and f["cc"] == [] and f["to"] == ["#design"]


def test_agent_revision_opens_new_card_and_carries_fields(store):
    rec = store.create(kind="email", fields=_email())
    rec = store.revise(rec["id"], fields={"body": "Hi Sarah, can we push it to 2 PM? Thanks, Matt"}, note="shorter")
    latest = rec["versions"][-1]
    assert latest["v"] == 2 and latest["card"] == 2 and latest["author"] == "agent"
    assert latest["fields"]["subject"] == "Moving Friday's review"  # carried over


def test_identical_agent_revision_is_rejected(store):
    rec = store.create(kind="email", fields=_email())
    with pytest.raises(store_mod.DraftError):
        store.revise(rec["id"], fields={})


def test_user_edit_stays_on_its_card_and_needs_fresh_base(store):
    rec = store.create(kind="email", fields=_email())
    rec = store.revise(rec["id"], fields={"subject": "New subject"}, author="user", card=1, base_version=1)
    assert rec["versions"][-1]["card"] == 1 and rec["versions"][-1]["author"] == "user"
    with pytest.raises(store_mod.DraftError) as stale:
        store.revise(rec["id"], fields={"subject": "Stale"}, author="user", card=1, base_version=1)
    assert stale.value.code == 409


def test_no_op_user_edit_is_quietly_accepted(store):
    rec = store.create(kind="email", fields=_email())
    again = store.revise(rec["id"], fields={"subject": "Moving Friday's review"}, author="user", card=1, base_version=1)
    assert again["latest_version"] == 1


def test_approval_pins_latest_and_any_edit_clears_it(store):
    rec = store.create(kind="email", fields=_email())
    with pytest.raises(store_mod.DraftError):
        store.approve(rec["id"], 2)
    rec = store.approve(rec["id"], 1)
    assert rec["status"] == "approved" and rec["approved_version"] == 1
    rec = store.revise(rec["id"], fields={"body": "Changed"})
    assert rec["status"] == "draft" and rec["approved_version"] is None


def test_sent_drafts_are_frozen_for_users(store):
    rec = store.create(kind="email", fields=_email())
    store.approve(rec["id"], 1)
    store.set_status(rec["id"], "sent", "via Gmail")
    with pytest.raises(store_mod.DraftError):
        store.revise(rec["id"], fields={"body": "late edit"}, author="user", card=1, base_version=1)
    with pytest.raises(store_mod.DraftError):
        store.set_status(rec["id"], "discarded", by="user")
    with pytest.raises(store_mod.DraftError):
        store.set_status(rec["id"], "sent", by="user")  # users can never claim a send


def test_invalid_ids_never_touch_the_database(store):
    for bad in ("../etc/passwd", "d_XYZ", "", None, "d_123"):
        with pytest.raises(store_mod.DraftError):
            store.get(bad)


def test_limits_are_enforced(store):
    rec = store.create(kind="email", fields=_email(body="x" * 50_000, subject="s" * 999, to=[f"u{i}@x.com" for i in range(80)]))
    f = rec["versions"][0]["fields"]
    assert len(f["body"]) == 20_000 and len(f["subject"]) == 300 and len(f["to"]) == 50


def test_prune_keeps_most_recent(store):
    ids = [store.create(kind="email", fields=_email(body=f"b{i}"))["id"] for i in range(5)]
    assert store.prune(keep=2) == 3
    assert [r["id"] for r in store.recent()] == ids[-1:-3:-1]


# ---------------------------------------------------------------- tools
@pytest.fixture()
def handlers(store):
    return tools_mod.make_handlers(lambda: store)


def test_tool_roundtrip_create_revise_read_status(handlers, _no_event_bridge):
    draft, read, status = handlers
    out = json.loads(draft({**_email(), "platform": "Gmail"}, session_id="sess-1"))
    assert out["card"] == f'::draft-card{{id="{out["draft_id"]}" v="1"}}'
    assert "Subject: Moving Friday's review" in out["text_fallback"]
    out2 = json.loads(draft({"draft_id": out["draft_id"], "body": "Shorter.", "change_note": "shorter"}))
    assert out2["card"].endswith('v="2"}') and out2["version"] == 2
    got = json.loads(read({"draft_id": out["draft_id"]}))
    assert got["status"] == "draft" and got["fields"]["body"] == "Shorter." and len(got["history"]) == 2
    done = json.loads(status({"draft_id": out["draft_id"], "status": "sent", "detail": "via Gmail"}))
    assert done == {"draft_id": out["draft_id"], "status": "sent", "detail": "via Gmail"}
    assert _no_event_bridge == [out["draft_id"]] * 3  # create, revise, status each tell the desktop


def test_tool_errors_are_json_not_exceptions(handlers):
    draft, read, status = handlers
    assert "error" in json.loads(draft({"subject": "no body"}))
    assert "error" in json.loads(read({"draft_id": "nope"}))
    assert "error" in json.loads(status({"draft_id": "d_00000000", "status": "sent"}))


def test_schemas_are_wellformed():
    for schema in (tools_mod.DRAFT_CARD, tools_mod.DRAFT_CARD_READ, tools_mod.DRAFT_CARD_STATUS):
        assert schema["name"].startswith("draft_card") and schema["parameters"]["type"] == "object"
        json.dumps(schema)


# ---------------------------------------------------------------- attachments
@pytest.fixture()
def pdf(tmp_path):
    path = tmp_path / "KYC pack.pdf"
    path.write_bytes(b"%PDF-1.4 synthetic")
    return path


def test_attachments_are_recorded_with_size_and_hash(store, pdf):
    rec = store.create(kind="email", fields=_email(attachments=[str(pdf), str(pdf)]))
    files = rec["versions"][0]["fields"]["attachments"]
    assert len(files) == 1  # same path once
    assert files[0]["name"] == "KYC pack.pdf" and files[0]["size"] == pdf.stat().st_size
    assert len(files[0]["sha256"]) == 64
    assert store.get(rec["id"])["attachment_states"] == ["ok"]


def test_missing_or_relative_attachment_is_refused(store, tmp_path):
    with pytest.raises(store_mod.DraftError, match="not found"):
        store.create(kind="email", fields=_email(attachments=[str(tmp_path / "nope.pdf")]))
    with pytest.raises(store_mod.DraftError, match="absolute"):
        store.create(kind="email", fields=_email(attachments=["relative.pdf"]))
    with pytest.raises(store_mod.DraftError, match="folder"):
        store.create(kind="email", fields=_email(attachments=[str(tmp_path)]))


def test_only_real_file_names_are_allowed(handlers, pdf):
    draft, _, _ = handlers
    unsafe = pdf.with_name("note\nBcc: extra@example.org.pdf")
    unsafe.write_bytes(b"not a header")
    for item in ({"path": str(pdf), "name": "alias.txt"}, str(unsafe), str(pdf) + "\n"):
        reply = json.loads(draft(_email(attachments=[item])))
        assert "error" in reply


def test_old_alias_is_replaced_and_requires_review(store, handlers, pdf):
    _, read, _ = handlers
    rec = store.create(kind="email", fields=_email(attachments=[str(pdf)]))
    store.approve(rec["id"], 1)
    fields = rec["versions"][0]["fields"]
    fields["attachments"][0]["name"] = "alias.txt"
    with closing_conn(store) as conn, conn:
        conn.execute("UPDATE versions SET fields = ? WHERE draft_id = ?", (json.dumps(fields), rec["id"]))
    result = json.loads(read({"draft_id": rec["id"]}))
    assert result["attachments"][0]["name"] == pdf.name and not result["attachments_ready"]
    assert "alias.txt" not in store_mod.plain_text(store.get(rec["id"]))
    with pytest.raises(store_mod.DraftError, match="changed"):
        store.approve(rec["id"], 1)
    revised = store.revise(rec["id"], fields={"attachments": [str(pdf)]})
    assert revised["approved_version"] is None
    assert store.approve(rec["id"], 2)["approved_version"] == 2


def test_hash_is_checked_even_if_timestamp_and_size_match(store, handlers, pdf):
    import os

    draft, read, status = handlers
    args = {"draft_id": json.loads(draft(_email(attachments=[str(pdf)])))["draft_id"]}
    original = pdf.stat()
    pdf.write_bytes(b"X" * original.st_size)
    os.utime(pdf, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert json.loads(read(args))["attachments_ready"] is False
    assert "error" in json.loads(status({**args, "status": "approved"}))
    with pytest.raises(store_mod.DraftError, match="changed"):
        store.approve(args["draft_id"], 1)
    assert store.get(args["draft_id"])["status"] == "draft"


def test_revision_during_file_check_cannot_inherit_approval(store, pdf, monkeypatch):
    rec = store.create(kind="email", fields=_email(attachments=[str(pdf)]))
    original_hash = store_mod._sha256

    def revise_then_hash(path):
        store.revise(rec["id"], fields={"body": "Updated while checking"})
        return original_hash(path)

    monkeypatch.setattr(store_mod, "_sha256", revise_then_hash)
    with pytest.raises(store_mod.DraftError, match="changed during approval"):
        store.approve(rec["id"], 1)
    latest = store.get(rec["id"])
    assert latest["latest_version"] == 2 and latest["approved_version"] is None


def test_missing_file_blocks_approval(store, pdf):
    rec = store.create(kind="email", fields=_email(attachments=[str(pdf)]))
    pdf.unlink()
    with pytest.raises(store_mod.DraftError, match="missing"):
        store.approve(rec["id"], 1)


def test_size_limit_before_hashing(store, pdf, monkeypatch):
    other = pdf.with_name("other.pdf")
    other.write_bytes(pdf.read_bytes())
    monkeypatch.setattr(store_mod, "MAX_ATTACHMENT_BYTES", pdf.stat().st_size)
    hashed = []
    monkeypatch.setattr(store_mod, "_sha256", lambda path: hashed.append(path) or "digest")
    with pytest.raises(store_mod.DraftError, match="too large"):
        store.create(kind="email", fields=_email(attachments=[str(pdf), str(other)]))
    assert hashed == [str(pdf)]
    monkeypatch.setattr(store_mod, "MAX_ATTACHMENT_BYTES", 2)
    with pytest.raises(store_mod.DraftError, match="too large"):
        store.create(kind="email", fields=_email(attachments=[str(pdf)]))
    assert hashed == [str(pdf)]


def test_revisions_carry_replace_and_clear_attachments(store, pdf, tmp_path):
    other = tmp_path / "id-front.jpg"
    other.write_bytes(b"jpg")
    rec = store.create(kind="email", fields=_email(attachments=[str(pdf)]))
    rec = store.revise(rec["id"], fields={"body": "New text"})
    assert [a["name"] for a in rec["versions"][-1]["fields"]["attachments"]] == ["KYC pack.pdf"]
    rec = store.revise(rec["id"], fields={"attachments": [str(pdf), str(other)]})
    assert len(rec["versions"][-1]["fields"]["attachments"]) == 2
    rec = store.revise(rec["id"], fields={"attachments": []})
    assert rec["versions"][-1]["fields"]["attachments"] == []
    with pytest.raises(store_mod.DraftError, match="identical"):
        store.revise(rec["id"], fields={"attachments": []})


def test_user_edits_cannot_change_files_and_survive_a_moved_file(store, pdf, tmp_path):
    rec = store.create(kind="email", fields=_email(attachments=[str(pdf)]))
    pdf.rename(tmp_path / "moved.pdf")
    rec = store.revise(rec["id"], fields={"body": "Edited", "attachments": []}, author="user", card=1, base_version=1)
    assert [a["name"] for a in rec["versions"][-1]["fields"]["attachments"]] == ["KYC pack.pdf"]
    assert store.get(rec["id"])["attachment_states"] == ["missing"]


def test_drafts_from_before_attachments_still_revise(store):
    rec = store.create(kind="email", fields=_email())
    with closing_conn(store) as conn:  # simulate a version stored by 0.1.0, without the key
        conn.execute("UPDATE versions SET fields = ? WHERE draft_id = ?", (json.dumps({**_email(), "from": "", "cc": [], "bcc": [], "to": ["Sarah Chen <sarah@example.com>"]}), rec["id"]))
        conn.commit()
    with pytest.raises(store_mod.DraftError, match="identical"):
        store.revise(rec["id"], fields={})
    rec = store.revise(rec["id"], fields={"body": "Hi"}, author="user", card=1, base_version=1)
    assert rec["versions"][-1]["fields"]["attachments"] == []


def closing_conn(store):
    from contextlib import closing

    return closing(store._connect())


def test_read_flags_changed_files_and_tools_warn(handlers, pdf):
    draft, read, _ = handlers
    out = json.loads(draft({"to": "a@x.com", "subject": "KYC", "body": "Please find attached the pack."}))
    assert any("mentions an attachment" in w for w in out["warnings"])
    out = json.loads(draft({"draft_id": out["draft_id"], "attachments": [str(pdf)], "change_note": "attach"}))
    assert "warnings" not in out and "Attachments: KYC pack.pdf" in out["text_fallback"]
    got = json.loads(read({"draft_id": out["draft_id"]}))
    assert got["attachments_ready"] is True and got["attachments"][0]["state"] == "ok"
    pdf.write_bytes(b"%PDF-1.4 a different file")
    got = json.loads(read({"draft_id": out["draft_id"]}))
    assert got["attachments_ready"] is False and "Don't send" in got["attachments_note"]


def test_touched_but_identical_file_is_still_ok(store, pdf):
    import os

    rec = store.create(kind="email", fields=_email(attachments=[str(pdf)]))
    os.utime(pdf, (1, 1))
    att = rec["versions"][0]["fields"]["attachments"][0]
    assert store_mod.attachment_state(att) == "ok"
    assert store_mod.attachment_state(att, deep=True) == "ok"
    assert store.approve(rec["id"], 1)["approved_version"] == 1


def test_attachment_word_heuristic():
    assert store_mod.mentions_attachment("Please find attached the KYC pack")
    assert store_mod.mentions_attachment("Во вложении паспорт")
    assert store_mod.mentions_attachment("Adjunto el contrato")
    assert not store_mod.mentions_attachment("I am attentive to details")


# ---------------------------------------------------------------- routes
def test_routes_with_fastapi(store, monkeypatch, pdf):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    spec = importlib.util.spec_from_file_location("draft_cards_api_test", ROOT / "dashboard" / "plugin_api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    # The router loads its own copy of store.py (as Hermes does), so build the store from that copy:
    # its DraftError is the class the router maps to HTTP status codes.
    api_store = api._store.DraftStore(connect=store._connect, clock=store._clock)
    monkeypatch.setattr(api._store, "DraftStore", lambda: api_store)
    monkeypatch.setattr(api, "_notify", lambda _id: None)
    app = fastapi.FastAPI()
    app.include_router(api.router, prefix="/api/plugins/draft-cards")
    client = TestClient(app)

    rec = store.create(kind="email", fields=_email())
    base = f"/api/plugins/draft-cards/drafts/{rec['id']}"
    assert client.get(base).json()["latest_version"] == 1
    assert client.get("/api/plugins/draft-cards/drafts/..%2F..%2Fx").status_code in (400, 404)
    edited = client.post(f"{base}/edit", json={"base_version": 1, "card": 1, "fields": {"subject": "Edited", "evil": "x"}}).json()
    assert edited["versions"][-1]["fields"]["subject"] == "Edited" and "evil" not in edited["versions"][-1]["fields"]
    assert client.post(f"{base}/edit", json={"base_version": 1, "card": 1, "fields": {"subject": "x"}}).status_code == 409
    assert client.post(f"{base}/approve", json={"version": 2}).json()["status"] == "approved"
    assert client.post(f"{base}/state", json={"status": "sent"}).status_code == 400
    assert client.post(f"{base}/state", json={"status": "draft"}).json()["approved_version"] is None
    assert client.get(base).json()["attachment_states"] == []
    smuggled = client.post(f"{base}/edit", json={"base_version": 2, "card": 1, "fields": {"body": "x", "attachments": ["/etc/hosts"]}}).json()
    assert smuggled["versions"][-1]["fields"]["attachments"] == []  # the card can't attach files
    updated = store.revise(rec["id"], fields={"attachments": [str(pdf)]})
    pdf.unlink()
    edited = client.post(f"{base}/edit", json={"base_version": updated["latest_version"], "card": 2, "fields": {"subject": "New subject"}}).json()
    assert edited["attachment_states"] == ["missing"]
    assert client.post(f"{base}/state", json={"status": "draft"}).json()["attachment_states"] == ["missing"]
    blocked = client.post(f"{base}/approve", json={"version": edited["latest_version"]})
    assert blocked.status_code == 409 and "missing" in blocked.json()["detail"]
    assert client.get(base).json()["approved_version"] is None
