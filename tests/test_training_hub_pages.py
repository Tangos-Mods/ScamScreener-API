from __future__ import annotations

import html
import json
import re
from dataclasses import replace
from pathlib import Path
from sqlite3 import OperationalError

import pytest
from fastapi.testclient import TestClient

from app.training_hub.config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TrainingHubSettings
from app.training_hub.core import admin_ops, common, rendering
from app.training_hub.core.access_policies import ACCESS_POLICY_DISABLE_SIGNUP, _access_policies, _set_access_policy
from app.training_hub.core.account_ops import _delete_user_account
from app.training_hub.core.admin_ops import _admin_audit_logs
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.session_auth import _create_session
from app.training_hub.infra import db as sqlite3
from app.training_hub.main import create_training_hub_app

SITES = Path(__file__).resolve().parents[1] / "sites"
PAGE_TEMPLATES = sorted(SITES.glob("*.html"))


@pytest.fixture
def settings(tmp_path: Path) -> TrainingHubSettings:
    return TrainingHubSettings(
        host="127.0.0.1",
        port=18080,
        database_url="",
        secret_key="test-secret-key-for-security-check-123456",
        session_ttl_minutes=240,
        max_upload_bytes=1024 * 1024,
        storage_dir=tmp_path / "data",
        pipeline_command="",
        project_root=tmp_path,
        admin_emails=set(),
        admin_usernames=set(),
        trusted_proxies=set(),
        enforce_origin_check=False,
    )


@pytest.fixture
def visitor(settings: TrainingHubSettings) -> TestClient:
    return TestClient(create_training_hub_app(settings), follow_redirects=False)


@pytest.fixture
def member(settings: TrainingHubSettings) -> TestClient:
    return _signed_in(settings, username="mia", is_admin=False)


@pytest.fixture
def admin(settings: TrainingHubSettings) -> TestClient:
    return _signed_in(settings, username="boss", is_admin=True)


def _signed_in(settings: TrainingHubSettings, *, username: str, is_admin: bool) -> TestClient:
    client = TestClient(create_training_hub_app(settings), follow_redirects=False)
    created_at = "2026-01-01T00:00:00Z"
    with sqlite3.connect(settings.database_path) as connection:
        user_id = connection.execute(
            "INSERT INTO users (created_at, username, email, password_hash, is_admin) VALUES (?, ?, ?, ?, ?)",
            (created_at, username, f"{username}@example.com", "unused", int(is_admin)),
        ).lastrowid
        connection.execute(
            """
            INSERT INTO external_identities (
                created_at, updated_at, user_id, provider, issuer, subject, email, username, last_login_at
            ) VALUES (?, ?, ?, 'github', 'https://github.com', ?, ?, ?, ?)
            """,
            (created_at, created_at, user_id, username, f"{username}@example.com", username, created_at),
        )
        connection.commit()
    token = _create_session(
        settings.database_path,
        user_id=int(user_id),
        ttl_minutes=settings.session_ttl_minutes,
        remote_addr="testclient",
        user_agent="testclient",
        secret_key=settings.secret_key,
    )
    client.cookies.set(SESSION_COOKIE_NAME, token)
    client.get("/dashboard")
    return client


def _case(case_id: str, text: str, label: str = "risk") -> dict[str, object]:
    return {
        "format": "training_case_v2",
        "schemaVersion": 2,
        "caseId": case_id,
        "caseData": {"label": label, "messages": [{"text": text}], "caseSignalTagIds": ["signal"]},
        "observedPipeline": {"outcomeAtCapture": "review"},
    }


def _upload(client: TestClient, *cases: dict[str, object], payload: bytes | None = None):
    content = payload if payload is not None else "\n".join(json.dumps(case) for case in cases).encode()
    return client.post(
        "/dashboard/upload",
        data={"csrf_token": client.cookies[CSRF_COOKIE_NAME]},
        files={"training_file": ("training-cases-v2.jsonl", content)},
    )


def _listed_cases(page: str) -> list[str]:
    return re.findall(r'<a href="/admin/cases/\d+[^"]*">([^<]+)</a>', page)


def test_visitors_see_the_landing_page_with_real_numbers(visitor: TestClient, member: TestClient) -> None:
    assert _upload(member, _case("case-a", "hello")).status_code == 201

    response = visitor.get("/")

    assert response.status_code == 200
    assert "Teach ScamScreener to spot scams" in response.text
    assert "<strong>1</strong> accounts" in response.text
    assert "<strong>1</strong> uploads so far" in response.text


def test_landing_page_offers_an_export_only_if_it_can_be_emailed(settings: TrainingHubSettings, visitor: TestClient) -> None:
    assert "Once signed in you can delete uploads and your account." in visitor.get("/").text

    with_email = _restarted(visitor, replace(settings, smtp_host="smtp.example.com", smtp_from_email="hub@example.com"))
    assert "export your data by email, or delete uploads and your account." in with_email.get("/").text


def test_signed_in_users_skip_the_landing_page(member: TestClient) -> None:
    response = member.get("/")

    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"


def test_upload_page_shows_how_many_cases_were_accepted(member: TestClient) -> None:
    response = _upload(member, _case("case-a", "hello"), _case("case-b", "hi"))

    assert response.status_code == 201
    assert 'data-state="done"' in response.text
    assert "2 of 2 cases accepted" in response.text
    assert "Upload 1: 2 new cases" in response.text


def test_upload_page_says_when_the_content_filter_held_cases_back(
    settings: TrainingHubSettings, member: TestClient
) -> None:
    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )

    response = _upload(member, _case("case-a", "hello"), _case("case-b", "join discord.gg/x"))
    assert response.status_code == 201
    assert 'data-state="held"' in response.text
    assert "1 of 2 cases accepted" in response.text
    assert "1 case was held back by the content filter" in response.text

    response = _upload(member, _case("case-c", "join discord.gg/y"))
    assert response.status_code == 202
    assert 'data-state="held"' in response.text
    assert "0 of 1 case accepted" in response.text


def test_upload_page_does_not_count_cases_an_admin_rejected_before(
    settings: TrainingHubSettings, member: TestClient, admin: TestClient
) -> None:
    _upload(member, _case("case-a", "hello"))
    _set_case_status(settings, "case-a", "rejected")
    _post(admin, "/admin/cases/rejected/delete")

    mixed = _upload(member, _case("case-a", "hello again"), _case("case-b", "hi")).text
    assert 'data-state="held"' in mixed
    assert "1 of 2 cases accepted" in mixed
    assert "1 skipped because an admin rejected it before" in mixed
    assert "Thank you!" in mixed

    nothing_new = _upload(member, _case("case-a", "hello once more")).text
    assert 'data-state="held"' in nothing_new
    assert "0 of 1 case accepted" in nothing_new
    assert "Thank you!" not in nothing_new


def test_upload_page_recognises_a_file_sent_twice(member: TestClient) -> None:
    _upload(member, _case("case-a", "hello"))

    response = _upload(member, _case("case-a", "hello"))

    assert response.status_code == 200
    assert "You already uploaded this file" in response.text


@pytest.mark.parametrize(
    ("payload", "status_code", "message"),
    [
        (b"", 400, "Uploaded file is empty."),
        (b"no json", 400, "Invalid JSON on line 1"),
        (b"x" * (1024 * 1024 + 1), 413, "The file is bigger than the limit of 1 MB."),
    ],
    ids=["empty", "broken", "too-big"],
)
def test_upload_page_explains_why_a_file_was_refused(
    member: TestClient, payload: bytes, status_code: int, message: str
) -> None:
    response = _upload(member, payload=payload)

    assert response.status_code == status_code
    assert 'data-state="error"' in response.text
    assert message in response.text
    assert ("This is not a case file from the mod." in response.text) == (status_code == 400)


def test_upload_box_names_the_exact_limit(settings: TrainingHubSettings, member: TestClient) -> None:
    page = _restarted(member, replace(settings, max_upload_bytes=1_500_000)).get("/dashboard").text

    assert 'data-max-bytes="1500000"' in page
    assert "Up to 1.4 MB per file." in page


@pytest.mark.parametrize("path", ["/dashboard", "/dashboard/uploads"])
def test_upload_lists_mark_files_that_were_held_back(
    settings: TrainingHubSettings, member: TestClient, path: str
) -> None:
    _upload(member, _case("case-a", "hello"))
    assert "/dashboard/uploads/1/download" in member.get(path).text
    assert "Held back</span>" not in member.get(path).text

    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )
    _upload(member, _case("case-b", "join discord.gg/x"))
    assert member.get(path).text.count("Held back</span>") == 1


@pytest.mark.parametrize("path", ["/dashboard", "/dashboard/uploads"])
def test_upload_lists_name_unusual_files_on_phones_too(member: TestClient, path: str) -> None:
    csrf_token = member.cookies[CSRF_COOKIE_NAME]
    for number, name in enumerate(["training-cases-v2.jsonl", "from-my-laptop.jsonl"]):
        content = json.dumps(_case(f"case-{number}", "hello")).encode()
        member.post("/dashboard/upload", data={"csrf_token": csrf_token}, files={"training_file": (name, content)})

    page = member.get(path).text
    # Once in the column of wide screens and once below the date, but the usual name only in the column
    assert page.count(">from-my-laptop.jsonl<") == 2
    assert page.count(">training-cases-v2.jsonl<") == 1


def test_a_new_case_shows_its_messages_and_can_be_reviewed(admin: TestClient, member: TestClient) -> None:
    _upload(member, _case("case-a", "free coins", label="safe"))

    page = admin.get("/admin/cases/1").text

    assert "<p>free coins</p>" in page
    chips = [_text(chip).strip() for chip in re.findall(r'<span class="chip .*?</span>', page, re.S)]
    assert chips[:2] == ["Submitted", "Safe"]
    assert [_hidden_fields(form)["action"] for form in _forms(page, "/admin/cases/1/status")] == ["approve", "reject"]


def test_case_list_filters_by_status_label_and_text(settings: TrainingHubSettings, admin: TestClient) -> None:
    _upload(admin, _case("case-a", "free coins"), _case("case-b", "free coins", "safe"), _case("case-c", "hello"))
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute("UPDATE training_cases SET status = 'approved' WHERE case_id = 'case-c'")
        connection.commit()

    def shown(query: str) -> list[str]:
        response = admin.get(f"/admin/cases?{query}")
        assert response.status_code == 200
        return sorted(_listed_cases(response.text))

    assert shown("") == ["case-a", "case-b", "case-c"]
    assert shown("status=approved") == ["case-c"]
    assert shown("status=submitted&label=safe") == ["case-b"]
    assert shown("label=risk&filter=coins") == ["case-a"]
    assert shown("filter=status:submitted+coins") == ["case-a", "case-b"]


def test_case_list_keeps_the_filter_in_its_links(admin: TestClient) -> None:
    _upload(admin, _case("case-a", "free <coins>"))

    page = admin.get("/admin/cases?status=submitted&filter=<coins>&sort_by=status&sort_dir=asc").text

    assert 'value="&lt;coins&gt;"' in page
    links = [link.replace("&amp;", "&") for link in re.findall(r'href="(/admin/cases\?[^"]+)"', page)]
    assert "/admin/cases?status=approved&label=&filter=%3Ccoins%3E&sort_by=status&sort_dir=asc" in links
    assert "/admin/cases?status=submitted&label=&filter=%3Ccoins%3E&sort_by=status&sort_dir=desc" in links
    assert "/admin/cases?status=submitted&label=&filter=%3Ccoins%3E&sort_by=updated&sort_dir=desc" in links


def test_the_way_back_leads_to_the_same_case_list(admin: TestClient) -> None:
    _upload(admin, *[_case(f"case-{name}", "free coins") for name in "abcd"], _case("case-e", "free coins", "safe"))
    wanted = "/admin/cases?status=submitted&label=risk&filter=coins&sort_by=case_id&sort_dir=asc"

    def shown(response) -> list[str]:
        assert response.status_code == 303
        page = admin.get(response.headers["location"]).text
        assert 'class="notice notice-ok"' in page
        assert re.search(r'aria-sort="ascending">\s*<a[^>]*>Case<', page)
        return _listed_cases(page)

    page = admin.get(wanted).text
    assert _listed_cases(page) == ["case-a", "case-b", "case-c", "case-d"]

    (form,) = _forms(page, "/admin/cases/1/delete")
    assert shown(admin.post(_action(form), data=_hidden_fields(form))) == ["case-b", "case-c", "case-d"]

    page = admin.get(html.unescape(re.search(r'<a href="([^"]+)">case-b</a>', page)[1])).text
    (form,) = _forms(page, "/admin/cases/2/label")
    page = admin.get(admin.post(_action(form), data=_hidden_fields(form)).headers["location"]).text
    form = _forms(page, "/admin/cases/2/status")[0]
    page = admin.get(admin.post(_action(form), data=_hidden_fields(form)).headers["location"]).text

    ways_back = [html.unescape(link) for link in re.findall(r'href="(/admin/cases\?[^"]*)"', page)]
    assert ways_back == [wanted, wanted]

    (form,) = _forms(page, "/admin/cases/2/delete")
    assert shown(admin.post(_action(form), data=_hidden_fields(form))) == ["case-c", "case-d"]


def test_cases_of_an_unfiltered_list_have_short_addresses(admin: TestClient) -> None:
    _upload(admin, _case("case-a", "hello"))

    assert '<a href="/admin/cases/1">case-a</a>' in admin.get("/admin/cases").text
    assert '<a class="back" href="/admin/cases">' in admin.get("/admin/cases/1").text


def test_case_list_says_how_many_cases_match(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_ops, "ADMIN_CASE_LIST_LIMIT", 2)
    _upload(admin, _case("case-a", "free coins"), _case("case-b", "free coins"), _case("case-c", "hello"))

    everything = _text(admin.get("/admin/cases").text)
    assert "The first 2 of 3 cases are listed. Sort, search or filter to see others." in everything
    assert "2 cases" in _text(re.search(r'<p class="list-end".*?</p>', admin.get("/admin/cases?filter=coins").text)[0])


def _check_boxes(page: str) -> dict[str, str]:
    """The name and the value of every case that can be selected in the list."""
    boxes = [dict(re.findall(r'([a-z-]+)="([^"]*)"', box)) for box in re.findall(r'<input type="checkbox"[^>]*>', page)]
    return {box["aria-label"].removeprefix("Select case "): box["value"] for box in boxes if box.get("name") == "cases"}


def _approve_selected(client: TestClient, page: str, *names: str):
    (form,) = _forms(page, "/admin/cases/approve")
    fields = {**_hidden_fields(form), "cases": [_check_boxes(page)[name] for name in names]}
    return client.post(_action(form), data=fields)


def test_several_waiting_cases_can_be_approved_from_the_list(settings: TrainingHubSettings, admin: TestClient) -> None:
    _upload(admin, *[_case(f"case-{name}", "free coins") for name in "abcd"], _case("case-e", "free coins", "safe"))
    _set_case_status(settings, "case-d", "approved")
    address = "/admin/cases?label=risk&filter=coins&sort_by=case_id&sort_dir=asc"
    page = admin.get(address).text
    assert _listed_cases(page) == ["case-a", "case-b", "case-c", "case-d"]
    assert list(_check_boxes(page)) == ["case-a", "case-b", "case-c"]

    response = _approve_selected(admin, page, "case-a", "case-c")

    assert response.status_code == 303
    assert response.headers["location"] == f"{address}&notice=Approved+2+cases."
    page = admin.get(response.headers["location"]).text
    assert _listed_cases(page) == ["case-a", "case-b", "case-c", "case-d"]
    assert list(_check_boxes(page)) == ["case-b"]
    entry = dict(_admin_audit_logs(settings.database_path)[0])
    assert (entry["action"], entry["actor_username"]) == ("case.approved", "boss")
    assert entry["details"] == "Approved 2 cases in the case list (ID 1, 3)."


def test_a_busy_database_does_not_cost_the_audit_entry(
    settings: TrainingHubSettings, admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _upload(admin, _case("case-a", "hello"))
    page = admin.get("/admin/cases").text
    original, conflicts = admin_ops._insert_audit_log, [OperationalError("database is locked")]

    def _insert(*args: object, **fields: object) -> None:
        if conflicts:
            raise conflicts.pop()
        original(*args, **fields)

    monkeypatch.setattr(admin_ops, "_insert_audit_log", _insert)
    response = _approve_selected(admin, page, "case-a")

    assert response.status_code == 303
    assert _admin_audit_logs(settings.database_path)[0]["details"] == "Approved 1 case in the case list (ID 1)."


def test_a_full_list_can_be_approved_at_once(settings: TrainingHubSettings, admin: TestClient) -> None:
    names = [f"case-{number}" for number in range(admin_ops.ADMIN_CASE_LIST_LIMIT)]
    _upload(admin, *[_case(name, "hello") for name in names])

    _approve_selected(admin, admin.get("/admin/cases").text, *names)

    assert set(_case_statuses(settings).values()) == {"approved"}


def test_a_check_box_only_submits_with_the_question_and_forgets_its_state(admin: TestClient) -> None:
    _upload(admin, _case("case-a", "hello"))

    page = admin.get("/admin/cases").text

    (form,) = _forms(page, "/admin/cases/approve")
    (box,) = re.findall(r'<input type="checkbox" name="cases"[^>]*>', page)
    assert f'form="{re.search(r' id="([^"]+)"', form)[1]}"' in box
    # Enter in a check box presses the first button of the form, even while the question is closed.
    assert 'formmethod="dialog"' in re.search(r"<button[^>]*>", form)[0]
    # A browser that fills in the old state of a reloaded list could select another case.
    assert 'autocomplete="off"' in box


def test_a_click_on_a_chat_selects_its_own_case(admin: TestClient) -> None:
    _upload(admin, _case("case-a", "one"), _case("case-b", "two"))

    page = admin.get("/admin/cases").text

    boxes = re.findall(r'<input type="checkbox" name="cases"[^>]* id="([^"]+)"[^>]* aria-describedby="([^"]+)">', page)
    chats = re.findall(r'<label class="case-chat" id="([^"]+)" for="([^"]+)">', page)
    assert len(set(boxes)) == 2
    assert boxes == [(box, chat) for chat, box in chats]


def test_the_case_list_has_everything_the_script_looks_for(admin: TestClient) -> None:
    _upload(admin, _case("case-a", "hello"))
    script = (SITES.parent / "js" / "hub.js").read_text(encoding="utf-8")

    page = admin.get("/admin/cases").text

    for hook in ('getElementById("approve")', '"[data-selected]"', '"[data-select-all]"', '".list"', '".case-chat"'):
        assert hook in script
    assert re.search(r'<details class="ask [^>]*>\s*<summary[^>]*>[^<]*</summary>\s*<form id="approve"', page)
    assert page.count(" data-selected>") == page.count('<table class="list') == 1
    # The script shows this check box, because it does nothing without it.
    assert re.search(r"<label hidden><input [^>]* data-select-all></label>", page)


@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_a_list_without_waiting_cases_has_nothing_to_select(
    settings: TrainingHubSettings, admin: TestClient, status: str
) -> None:
    _upload(admin, _case("case-a", "hello"), _case("case-b", "hello"))
    _set_case_status(settings, "case-a", status)

    page = admin.get(f"/admin/cases?status={status}").text

    assert _listed_cases(page) == ["case-a"]
    assert "checkbox" not in page
    assert _forms(page, "/admin/cases/approve") == []


def test_approving_without_a_selection_changes_nothing(settings: TrainingHubSettings, admin: TestClient) -> None:
    _upload(admin, _case("case-a", "hello"))

    response = _approve_selected(admin, admin.get("/admin/cases").text)

    assert "Select the cases first" in _text(admin.get(response.headers["location"]).text)
    assert _case_statuses(settings) == {"case-a": "submitted"}
    assert _admin_audit_logs(settings.database_path)[0]["action"] != "case.approved"


def test_a_case_that_was_updated_in_the_meantime_is_left_out(settings: TrainingHubSettings, admin: TestClient) -> None:
    _upload(admin, _case("case-a", "one"), _case("case-b", "two"), _case("case-c", "three"))
    page = admin.get("/admin/cases").text
    _upload(admin, _case("case-a", "a chat that nobody has seen"), _case("case-b", "two"))

    response = _approve_selected(admin, page, "case-a", "case-b", "case-c")

    page = _text(admin.get(response.headers["location"]).text)
    assert "Approved 2 cases." in page
    assert "1 case was left out, because it was changed, rejected or deleted in the meantime." in page
    assert _case_statuses(settings) == {"case-a": "submitted", "case-b": "approved", "case-c": "approved"}


def test_the_admin_is_told_how_many_cases_were_left_out(admin: TestClient) -> None:
    _upload(admin, _case("case-a", "one"), _case("case-b", "two"))
    page = admin.get("/admin/cases").text
    _upload(admin, _case("case-a", "one, changed"), _case("case-b", "two, changed"))

    response = _approve_selected(admin, page, "case-a", "case-b")

    page = _text(admin.get(response.headers["location"]).text)
    assert "2 cases were left out, because they were changed, rejected or deleted in the meantime." in page
    assert "notice=" not in response.headers["location"]


def test_approving_the_same_selection_twice_is_no_mistake(settings: TrainingHubSettings, admin: TestClient) -> None:
    _upload(admin, _case("case-a", "one"), _case("case-b", "two"))
    page = admin.get("/admin/cases").text
    _approve_selected(admin, page, "case-a", "case-b")
    entries = len(_admin_audit_logs(settings.database_path))

    page = admin.get(_approve_selected(admin, page, "case-a", "case-b").headers["location"]).text

    assert "Everything you selected is approved." in page
    assert "notice-error" not in page
    assert len(_admin_audit_logs(settings.database_path)) == entries


@pytest.mark.parametrize(
    "cases",
    [["1"], ["case-a"], ["-1 2026-01-01T00:00:00Z"], [f"{2**63} 2026-01-01T00:00:00Z"], ["1 2026"] * 201],
    ids=["no date", "no number", "negative", "too large", "too many"],
)
def test_a_selection_that_the_list_cannot_send_is_refused(
    settings: TrainingHubSettings, admin: TestClient, cases: list[str]
) -> None:
    _upload(admin, _case("case-a", "hello"))

    assert _post(admin, "/admin/cases/approve", cases=cases).status_code == 422

    assert _case_statuses(settings) == {"case-a": "submitted"}


def test_only_admins_with_a_valid_form_approve_cases(
    settings: TrainingHubSettings, admin: TestClient, member: TestClient, visitor: TestClient
) -> None:
    _upload(admin, _case("case-a", "hello"))
    fields = {"cases": _check_boxes(admin.get("/admin/cases").text)["case-a"]}
    visitor.get("/login")

    assert _post(member, "/admin/cases/approve", **fields).status_code == 403
    assert _post(visitor, "/admin/cases/approve", **fields).headers["location"].startswith("/login")
    assert admin.post("/admin/cases/approve", data={"csrf_token": "wrong", **fields}).status_code == 403
    assert _case_statuses(settings) == {"case-a": "submitted"}


def test_the_list_shows_the_chat_of_waiting_cases_as_text(settings: TrainingHubSettings, admin: TestClient) -> None:
    case = _case("case-a", "")
    case["caseData"]["messages"] = [{"text": text} for text in ("<b>free</b> coins", "two", "three", "four", "five")]
    _upload(admin, case, _case("case-b", "already read"), _case("case-c", " "))
    _set_case_status(settings, "case-b", "approved")

    page = admin.get("/admin/cases").text

    assert "<q>&lt;b&gt;free&lt;/b&gt; coins</q>" in page
    assert "+ 2 more messages" in _text(page)
    assert "already read" not in page
    assert list(_check_boxes(page)) == ["case-a"]
    assert page.count("Open this case to review it.") == 1


def test_a_cut_emoji_does_not_break_the_case_pages(admin: TestClient) -> None:
    case = _case("case-a", "")
    case["caseData"]["messages"] = [{"index": "0 \ud83d", "text": "free coins \ud83d"}]
    case["caseData"]["caseSignalTagIds"] = ["tag \ud83d"]
    case["observedPipeline"]["stageResults"] = [{"stageId": "stage.rule", "reason": "says \ud83d"}]
    _upload(admin, case, _case("case-b", "whole emoji \U0001f600"))

    page = admin.get("/admin/cases").text

    assert "<q>free coins ?</q>" in page
    assert "<q>whole emoji \U0001f600</q>" in page
    detail = admin.get("/admin/cases/1").text
    assert "free coins ?" in detail
    assert "says ?" in detail


def test_case_list_offers_the_order_as_links(admin: TestClient) -> None:
    _upload(admin, _case("case-a", "hello"))

    def order(query: str) -> list[tuple[str, str]]:
        page = admin.get(f"/admin/cases?status=submitted&{query}").text
        nav = re.search(r'<nav class="pills" aria-label="Order">.*?</nav>', page, re.S)[0]
        assert nav.count("status=submitted") == nav.count("<a ")
        return re.findall(r'<a [^>]*?( aria-current="true")?>([^<]+)</a>', nav)

    assert order("") == [(' aria-current="true"', "Newest"), ("", "Oldest")]
    assert order("sort_by=updated&sort_dir=asc") == [("", "Newest"), (' aria-current="true"', "Oldest")]
    assert order("sort_by=status&sort_dir=asc") == [("", "Newest"), ("", "Oldest")]


def test_an_empty_list_of_rejected_cases_says_where_they_went(settings: TrainingHubSettings, admin: TestClient) -> None:
    _upload(admin, _case("case-a", "hello"))
    _set_case_status(settings, "case-a", "rejected")
    explanation = "Once the content of a rejected case is deleted, only its ID is kept."
    assert explanation not in admin.get("/admin/cases?status=rejected").text

    _post(admin, "/admin/cases/rejected/delete")

    assert explanation in admin.get("/admin/cases?status=rejected").text
    assert explanation not in admin.get("/admin/cases?status=approved").text


def test_the_question_before_a_deletion_cuts_long_case_ids(admin: TestClient) -> None:
    _upload(admin, _case("W" * 128, "hello"))

    (form,) = _forms(admin.get("/admin/cases").text, "/admin/cases/1/delete")

    assert f"Delete case {'W' * 23}…?" in form
    assert "W" * 24 not in form


def test_messages_name_a_case_like_the_list_and_the_audit_log_has_its_full_id(
    settings: TrainingHubSettings, admin: TestClient
) -> None:
    full_id = "case_112d4095-6b0f-4f3e-9a53-0a4f4f1f7d10-review-21"
    _upload(admin, _case(full_id, "hello"))
    (short_id,) = _listed_cases(admin.get("/admin/cases").text)
    assert short_id != full_id

    for action, message in [
        ("/admin/cases/1/status", f"Approved case {short_id}."),
        ("/admin/cases/1/label", f"Marked case {short_id} as safe."),
        ("/admin/cases/1/delete", f"Deleted case {short_id}."),
    ]:
        form = _forms(admin.get("/admin/cases/1").text, action)[0]
        page = admin.get(admin.post(_action(form), data=_hidden_fields(form)).headers["location"]).text
        assert message in page
        assert _admin_audit_logs(settings.database_path)[0]["details"] == message.replace(short_id, full_id)


def test_a_score_of_zero_is_a_score(admin: TestClient) -> None:
    case = _case("case-a", "hello")
    case["observedPipeline"] = {
        "scoreAtCapture": 0,
        "stageResults": [{"stageId": "stage.rule", "outcome": "pass", "score": 0}, {"stageId": "stage.trend"}],
    }
    _upload(admin, case)

    page = admin.get("/admin/cases/1").text

    assert re.findall(r'<td class="num"><strong>([^<]*)</strong></td>', page) == ["0", "-"]


def test_wrong_address_shows_a_page_and_the_api_keeps_json(visitor: TestClient) -> None:
    page = visitor.get("/nothing-here")
    assert page.status_code == 404
    assert page.headers["content-type"].startswith("text/html")
    assert 'href="/"' in page.text

    api = visitor.get("/api/v1/nothing-here")
    assert api.status_code == 404
    assert api.json() == {"detail": "Not Found"}


def test_forbidden_and_malformed_requests_show_a_page(member: TestClient) -> None:
    forbidden = member.get("/admin/cases")
    assert forbidden.status_code == 403
    assert "Admin access required." in forbidden.text
    assert 'href="/dashboard"' in forbidden.text

    malformed = member.get("/dashboard/uploads/not-a-number/download")
    assert malformed.status_code == 422
    assert malformed.headers["content-type"].startswith("text/html")


def test_blocked_requests_show_a_page(settings: TrainingHubSettings) -> None:
    strict = replace(settings, enforce_origin_check=True)
    client = TestClient(create_training_hub_app(strict), follow_redirects=False)

    response = client.post("/logout", headers={"origin": "https://elsewhere.example"})

    assert response.status_code == 403
    assert "Invalid request origin." in response.text
    assert response.headers["content-type"].startswith("text/html")


def test_error_pages_say_what_to_do(member: TestClient) -> None:
    too_old = member.post("/logout", data={"csrf_token": "from-yesterday"})
    assert too_old.status_code == 403
    assert "This page was open too long" in too_old.text
    assert "Nothing was changed." in too_old.text
    assert "CSRF" not in _text(too_old.text)

    typed_by_hand = member.get("/dashboard/upload")
    assert typed_by_hand.status_code == 405
    assert typed_by_hand.headers["allow"] == "POST"
    assert "This address only works through a button on its page." in typed_by_hand.text


def test_too_many_requests_say_when_it_goes_on(settings: TrainingHubSettings, visitor: TestClient) -> None:
    client = _restarted(visitor, replace(settings, enable_rate_limit=True))
    for _ in range(20):
        assert client.get("/auth/external/github").status_code == 303

    limited = client.get("/auth/external/github")

    assert limited.status_code == 429
    minutes = -(-int(limited.headers["retry-after"]) // 60)
    assert f"It works again in {minutes} minute" in limited.text


def test_unexpected_errors_show_a_page_without_details(settings: TrainingHubSettings) -> None:
    app = create_training_hub_app(settings)

    def broken() -> None:
        raise RuntimeError("secret detail")

    app.add_api_route("/broken", broken)
    app.add_api_route("/api/v1/broken", broken)
    client = TestClient(app, raise_server_exceptions=False)

    page = client.get("/broken")
    assert page.status_code == 500
    assert "Something broke on our side" in page.text
    assert "secret detail" not in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store, max-age=0"

    api = client.get("/api/v1/broken")
    assert (api.status_code, api.text) == (500, "Internal Server Error")


def test_fonts_and_pictures_are_served(visitor: TestClient) -> None:
    assert visitor.get("/css/fonts/nunito.woff2").headers["content-type"] == "font/woff2"
    assert visitor.get("/css/img/mark-training.svg").headers["content-type"].startswith("image/svg+xml")


def test_styles_and_scripts_carry_a_version(visitor: TestClient) -> None:
    page = visitor.get("/login").text

    links = re.findall(r'(?:href|src)="(/(?:css|js)/[^"]+\.(?:css|js)[^"]*)"', page)

    assert links
    assert all(re.search(r"\?v=[0-9a-f]{10}$", link) for link in links)


@pytest.mark.parametrize("template", PAGE_TEMPLATES, ids=lambda path: path.name)
def test_templates_follow_the_content_security_policy(template: Path) -> None:
    text = template.read_text(encoding="utf-8")

    assert not re.search(r"<[^>]*\sstyle\s*=", text)
    assert not re.search(r"<[^>]*\son[a-z]+\s*=", text)
    assert not re.search(r"<script(?![^>]*\ssrc=)", text)
    assert "<style" not in text


def test_numbers_dates_and_sizes_are_easy_to_read() -> None:
    assert common._format_integer_grouped(1286) == "1,286"
    assert common._format_integer_grouped(-1234567) == "-1,234,567"
    assert common._format_integer_grouped(None) == ""
    assert common._format_day_time("2026-12-09T16:03:59Z") == "9 Dec 2026, 16:03"
    assert common._format_day_time("2026-12-21T19:42:00+01:00") == "21 Dec 2026, 18:42"
    assert common._format_day_time(None) == ""
    assert common._format_day_time("unknown") == "unknown"
    assert common._format_file_size(512) == "512 B"
    assert common._format_file_size(829_440) == "810 KB"
    assert common._format_file_size(1_258_291) == "1.2 MB"
    assert common._format_file_size(5 * 1024 * 1024) == "5 MB"


def test_devices_get_a_friendly_name() -> None:
    webkit = "AppleWebKit/537.36 (KHTML, like Gecko)"
    names = {
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:146.0) Gecko/20100101 Firefox/146.0": "Firefox on Windows",
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) {webkit} Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0": "Edge on Windows",
        f"Mozilla/5.0 (Linux; Android 10; K) {webkit} Chrome/143.0.0.0 Mobile Safari/537.36": "Chrome on Android",
        f"Mozilla/5.0 (X11; Linux x86_64) {webkit} Chrome/143.0.0.0 Safari/537.36 OPR/125.0.0.0": "Opera on Linux",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.1 Safari/605.1.15": "Safari on Mac",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/143.0.7499.92 Mobile/15E148 Safari/604.1": "Chrome on iPhone",
        "Mozilla/5.0 (Windows NT 10.0)": "Windows",
        "curl/8.5.0": "Unknown device",
        "-": "Unknown device",
        None: "Unknown device",
    }

    assert {agent: common._format_device_name(agent) for agent in names} == names


def test_deleted_accounts_leave_no_row_that_points_to_them(settings: TrainingHubSettings, admin: TestClient) -> None:
    # MariaDB refuses to delete a user while such a row exists, SQLite only lists it
    _signed_in(settings, username="second-boss", is_admin=True)
    _upload(admin, _case("case-a", "hello"))
    with sqlite3.connect(settings.database_path) as connection:
        user_id = connection.execute("SELECT id FROM users WHERE username = 'boss'").fetchone()[0]
    _create_content_scrub_rule(
        settings.database_path, actor_user_id=user_id, pattern_text="spam", match_mode="contains", use_regex=False
    )
    _set_access_policy(
        settings.database_path, policy_key=ACCESS_POLICY_DISABLE_SIGNUP, enabled=True, actor_user_id=user_id
    )

    assert _delete_user_account(settings, user_id)["ok"]

    with sqlite3.connect(settings.database_path) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM content_scrub_rules").fetchone()[0] == 1


def _restarted(client: TestClient, settings: TrainingHubSettings) -> TestClient:
    again = TestClient(create_training_hub_app(settings), follow_redirects=False)
    again.cookies.update(client.cookies)
    return again


def _post(client: TestClient, path: str, **fields: str):
    return client.post(path, data={"csrf_token": client.cookies[CSRF_COOKIE_NAME], **fields})


def _link_client(settings: TrainingHubSettings, client_id: str) -> None:
    now = "2026-01-02T03:04:05Z"
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            "INSERT INTO client_identities (created_at, normalized_client_id, linked_user_id, linked_at, last_seen_at) VALUES (?, ?, 1, ?, ?)",
            (now, client_id, now, now),
        )
        connection.commit()


def _confirm_link(html: str) -> str:
    (link,) = re.findall(r'href="(/account/confirm/external/[^"]*)"', html)
    return link


def _question(html: str, action: str) -> str:
    return next(part for part in re.findall(r"<details.*?</details>", html, re.S) if f'action="{action}"' in part)


def test_session_list_tells_the_devices_apart(settings: TrainingHubSettings, member: TestClient) -> None:
    alone = member.get("/account/sessions").text
    assert alone.count("This device") == 1
    assert "/revoke" not in alone

    _create_session(
        settings.database_path,
        user_id=1,
        ttl_minutes=60,
        remote_addr="198.51.100.23",
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:146.0) Gecko/20100101 Firefox/146.0",
        secret_key=settings.secret_key,
    )
    both = member.get("/account/sessions").text
    assert both.count("This device") == 1
    assert 'aria-label="Sign out Firefox on Windows, session 2"' in both
    assert 'action="/account/sessions/1/revoke"' not in both

    assert "Signed out session 2." in _post(member, "/account/sessions/2/revoke").text
    assert "That session has already ended." in _post(member, "/account/sessions/2/revoke").text
    everywhere = _post(member, "/account/sessions/revoke-others").text
    assert "Signed out everywhere else. Sessions ended: 0." in everywhere


def test_every_signed_in_page_names_the_account(member: TestClient) -> None:
    menu = member.get("/account/sessions").text.partition('class="side-user"')[2]

    assert ">mia</strong>" in menu
    assert "Your account on this hub is mia, mia@example.com." in member.get("/account/security").text


def test_security_page_says_why_the_admin_pages_are_locked(settings: TrainingHubSettings, admin: TestClient) -> None:
    assert "admin-mfa-setup" not in admin.get("/account/security").text

    page = _restarted(admin, replace(settings, admin_mfa_required=True)).get("/account/security").text

    assert '/account/security?notice=Complete+MFA+setup#admin-mfa-setup"' in page
    assert 'id="admin-mfa-setup"' in page


def test_confirm_page_comes_before_the_provider(settings: TrainingHubSettings, member: TestClient) -> None:
    _link_client(settings, "7d0f8e2b-41c7-4c1d-9a52-3f2a9c147b1e")
    member = _restarted(member, replace(settings, github_oauth_client_id="id", github_oauth_client_secret="secret"))

    question = _question(member.get("/account/clients").text, "/account/clients/1/unlink")
    assert "Unlink client 7d0f8e2b?" in question
    assert ">Unlink</button>" in question

    # A form may not lead on to another site, form-action 'self' counts for its redirects too
    assert _post(member, "/account/clients/1/unlink").headers["location"] == "/account/confirm"
    page = member.get("/account/confirm")
    assert page.status_code == 200
    assert "<h1>Unlink this client</h1>" in page.text
    assert "Client ID: 7d0f8e2b-41c7-4c1d-9a52-3f2a9c147b1e" in page.text
    assert _confirm_link(page.text).startswith("/account/confirm/external/github?")
    assert '<a class="btn btn-soft" href="/account/clients">' in page.text


def test_a_confirm_page_never_answers_the_question_of_another_tab(settings: TrainingHubSettings, member: TestClient) -> None:
    _link_client(settings, "7d0f8e2b-41c7-4c1d-9a52-3f2a9c147b1e")
    member = _restarted(member, replace(settings, github_oauth_client_id="id", github_oauth_client_secret="secret"))
    _post(member, "/account/clients/1/unlink")
    first_tab = _confirm_link(member.get("/account/confirm").text)
    _post(member, "/account/privacy/account/delete", confirmation="DELETE MY ACCOUNT")
    assert "<h1>Delete your account</h1>" in member.get("/account/confirm").text

    refused = member.get(first_tab)

    assert refused.status_code == 303
    assert "no+longer+valid" in refused.headers["location"]

    _post(member, "/account/clients/1/unlink")
    started = member.get(_confirm_link(member.get("/account/confirm").text))
    assert started.status_code == 200
    assert "https://github.com/login/oauth/authorize?" in started.text


def test_a_client_that_cannot_be_linked_is_named_before_the_provider(
    settings: TrainingHubSettings, member: TestClient, admin: TestClient
) -> None:
    mine, theirs, unknown = (f"7d0f8e2b-41c7-4c1d-9a52-3f2a9c147b1{end}" for end in "abc")
    _link_client(settings, mine)
    _link_client(settings, theirs)
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute("UPDATE client_identities SET linked_user_id = 2 WHERE normalized_client_id = ?", (theirs,))
        connection.commit()

    refused = _post(member, "/account/clients/link", client_id=unknown)
    assert refused.status_code == 404
    assert "Client ID is unknown. Upload once from the mod before linking it here." in refused.text
    assert f'value="{unknown}"' in refused.text

    taken = _post(member, "/account/clients/link", client_id=theirs)
    assert taken.status_code == 409
    assert "Client ID is already linked to another account." in taken.text

    known = _post(member, "/account/clients/link", client_id=mine.upper())
    assert known.status_code == 409
    assert "Client ID is already linked to your account." in known.text


@pytest.mark.parametrize(
    ("path", "other_path"),
    [
        ("/account/privacy/data/purge", "/account/privacy/account/delete"),
        ("/account/privacy/account/delete", "/account/privacy/data/purge"),
    ],
)
def test_wrong_confirmation_keeps_only_that_question_open(member: TestClient, path: str, other_path: str) -> None:
    response = _post(member, path, confirmation="yes please")

    assert response.status_code == 400
    question = _question(response.text, path)
    assert re.match(r"<details[^>]* open[ >]", question)
    assert 'value="yes please"' in question
    assert 'role="alert"' in question
    other = _question(response.text, other_path)
    assert not re.match(r"<details[^>]* open[ >]", other)
    assert "yes please" not in other
    assert 'role="alert"' not in other


def test_questions_have_a_name_and_errors_belong_to_their_field(member: TestClient) -> None:
    _upload(member, _case("case-a", "hello"))

    assert 'class="ask-box" aria-label="Delete upload 1?"' in member.get("/dashboard/uploads").text
    assert 'class="form" aria-label="Delete your account?"' in member.get("/account/privacy").text

    refused = _post(member, "/account/privacy/data/purge", confirmation="erase it").text
    assert refused.count('aria-invalid="true" aria-describedby="question-error"') == 1
    assert refused.count('id="question-error"') == 1


def test_exports_need_email_and_show_their_state(settings: TrainingHubSettings, member: TestClient) -> None:
    request_form = 'action="/account/privacy/data-export/request"'
    without_email = member.get("/account/privacy").text
    assert request_form not in without_email
    assert "exports are switched off" in without_email

    member = _restarted(member, replace(settings, smtp_host="smtp.example.com", smtp_from_email="hub@example.com"))
    ready = member.get("/account/privacy").text
    assert request_form in ready
    assert " disabled>Request export" not in ready

    with sqlite3.connect(settings.database_path) as connection:
        for status, size, error in [("sent", 184320, ""), ("failed", 0, "Mailbox full"), ("pending", 0, "")]:
            connection.execute(
                """
                INSERT INTO data_export_requests (user_id, created_at, requested_email, status, size_bytes, delivery_error)
                VALUES (1, '2026-01-02T03:04:05Z', 'mia@example.com', ?, ?, ?)
                """,
                (status, size, error),
            )
        connection.commit()
    waiting = member.get("/account/privacy").text
    assert " disabled>Request export" in waiting
    assert all(text in waiting for text in ("Sent</span>", "180 KB", "Failed</span>", "Mailbox full", "Pending</span>"))


def _set_case_status(settings: TrainingHubSettings, case_id: str, status: str) -> None:
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute("UPDATE training_cases SET status = ? WHERE case_id = ?", (status, case_id))
        connection.commit()


def _case_statuses(settings: TrainingHubSettings) -> dict[str, str]:
    with sqlite3.connect(settings.database_path) as connection:
        return dict(tuple(row) for row in connection.execute("SELECT case_id, status FROM training_cases").fetchall())


def _log_action(settings: TrainingHubSettings, action: str, times: int) -> None:
    with sqlite3.connect(settings.database_path) as connection:
        for _ in range(times):
            connection.execute(
                "INSERT INTO audit_logs (created_at, action, details) VALUES (?, ?, '')",
                (common._now_utc_iso(), action),
            )
        connection.commit()


def _add_run(settings: TrainingHubSettings, status: str) -> int:
    with sqlite3.connect(settings.database_path) as connection:
        run_id = connection.execute(
            """
            INSERT INTO training_runs (
                created_at, started_by_user_id, upload_count, case_count, status, command, bundle_path, output_log
            ) VALUES ('2026-12-21T04:10:00Z', 1, 9, 1597, ?, '', 'bundle.jsonl', '')
            """,
            (status,),
        ).lastrowid
        connection.commit()
    return int(run_id)


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def test_admin_overview_starts_with_the_cases_that_wait(settings: TrainingHubSettings, admin: TestClient) -> None:
    assert "Nothing is waiting for review" in admin.get("/admin").text

    _upload(admin, _case("case-a", "one"), _case("case-b", "two"), _case("case-c", "three"), _case("case-d", "four"))
    _set_case_status(settings, "case-a", "approved")
    _set_case_status(settings, "case-b", "rejected")
    page = admin.get("/admin").text

    assert "2 cases are waiting for review" in page
    assert 'href="/admin/cases?status=submitted"' in page

    _set_case_status(settings, "case-c", "approved")
    assert "1 case is waiting for review" in admin.get("/admin").text


def test_admin_overview_warns_about_failed_sign_ins(settings: TrainingHubSettings, admin: TestClient) -> None:
    _log_action(settings, "auth.login.failed", settings.security_alert_failed_login_threshold - 1)
    page = _text(admin.get("/admin").text)
    assert "All quiet 9 failed sign-ins in the last 15 minutes." in page

    _log_action(settings, "auth.login.failed", 1)
    page = _text(admin.get("/admin").text)
    assert "All quiet" not in page
    # One address gets no more entries than the warning needs, so there can have been more.
    assert "Many failed sign-ins At least 10 in the last 15 minutes." in page


def test_admin_overview_offers_the_quarantine_only_when_it_holds_cases(
    settings: TrainingHubSettings, admin: TestClient
) -> None:
    assert "/admin/quarantine/bundle" not in admin.get("/admin").text

    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )
    _upload(admin, _case("case-a", "hello"), _case("case-b", "join discord.gg/x"))
    page = admin.get("/admin").text

    assert 'href="/admin/quarantine/bundle"' in page
    assert "1 case in 1 file" in _text(page)
    assert admin.get("/admin/quarantine/bundle").status_code == 200


def test_admin_overview_says_what_the_retention_run_deletes(settings: TrainingHubSettings) -> None:
    days = {
        "uploads": 361,
        "bundles": 362,
        "audit_logs": 183,
        "backups": 34,
        "sessions": 35,
        "password_reset": 6,
        "rate_limit": 8,
    }
    admin = _signed_in(
        replace(settings, **{f"retention_{name}_days": count for name, count in days.items()}),
        username="boss",
        is_admin=True,
    )

    form = re.search(r'<form method="post" action="/admin/retention/run".*?</form>', admin.get("/admin").text, re.S)

    assert form
    assert re.findall(r"(\d+) days", form.group()) == [str(count) for count in days.values()]


@pytest.mark.parametrize(
    ("page", "action", "lands_on"),
    [
        ("/admin", "/admin/train", "/admin/runs"),
        ("/admin/runs", "/admin/train", "/admin/runs"),
        ("/admin", "/admin/retention/run", "/admin"),
        ("/admin/system", "/admin/retention/run", "/admin/system"),
        ("/admin", "/admin/cases/rejected/delete", "/admin"),
    ],
)
def test_reloading_after_an_admin_action_does_not_repeat_it(
    admin: TestClient, page: str, action: str, lands_on: str
) -> None:
    (form,) = _forms(admin.get(page).text, action)

    response = admin.post(action, data=_hidden_fields(form))

    assert response.status_code == 303
    assert response.headers["location"].split("?")[0] == lands_on
    assert 'class="notice' in admin.get(response.headers["location"]).text


def test_retention_only_goes_back_to_pages_that_offer_it(admin: TestClient) -> None:
    response = _post(admin, "/admin/retention/run", return_to="https://example.org/")

    assert response.headers["location"].startswith("/admin?notice=")


def test_a_new_bundle_shows_up_in_the_list_of_runs(settings: TrainingHubSettings, admin: TestClient) -> None:
    failed = admin.get(_post(admin, "/admin/train").headers["location"]).text
    assert "No accepted uploads available for training." in failed
    assert "No bundles yet" in failed

    _upload(admin, _case("case-a", "hello"))
    failed = admin.get(_post(admin, "/admin/train").headers["location"]).text
    assert "No approved cases available for training." in failed
    assert "No bundles yet" in failed

    _set_case_status(settings, "case-a", "approved")
    built = admin.get(_post(admin, "/admin/train").headers["location"]).text
    assert "Training bundle built successfully." in built
    assert 'href="/admin/runs/1/bundle"' in built


def test_deleting_rejected_cases_says_how_many_it_were(settings: TrainingHubSettings, admin: TestClient) -> None:
    def delete() -> str:
        return admin.get(_post(admin, "/admin/cases/rejected/delete").headers["location"]).text

    assert "No rejected case has content left to delete." in delete()

    _upload(admin, _case("case-a", "one"), _case("case-b", "two"), _case("case-c", "three"))
    _set_case_status(settings, "case-a", "rejected")
    assert "Deleted the content of 1 rejected case." in delete()

    _set_case_status(settings, "case-b", "rejected")
    _set_case_status(settings, "case-c", "rejected")
    assert "Deleted the content of 2 rejected cases." in delete()


def test_run_list_offers_a_download_only_for_built_bundles(settings: TrainingHubSettings, admin: TestClient) -> None:
    assert "No bundles yet" in admin.get("/admin/runs").text

    ready, failed, unknown = (_add_run(settings, status) for status in ["prepared", "failed", "<queued>"])
    page = admin.get("/admin/runs").text

    assert f'href="/admin/runs/{ready}/bundle"' in page
    assert f'href="/admin/runs/{failed}/bundle"' not in page
    assert "&lt;queued&gt;" in page
    assert "<queued>" not in page
    assert f"No. {unknown}" in page
    assert all(text in _text(page) for text in ["Ready", "Failed", "1,597", "21 Dec 2026, 04:10", "boss"])


def test_statistics_split_all_cases_by_review_state(settings: TrainingHubSettings, admin: TestClient) -> None:
    empty = admin.get("/admin/analytics/statistics").text
    assert "No cases yet" in empty
    assert 'class="split-bar"' not in empty

    _upload(admin, _case("case-a", "one"), _case("case-b", "two"), _case("case-c", "three"), _case("case-d", "four"))
    _set_case_status(settings, "case-a", "approved")
    page = admin.get("/admin/analytics/statistics").text

    split = re.search(r'<div class="split-bar".*?</div>', page, re.S)
    assert split
    assert re.findall(r'<svg class="part-(\w+)" width="([\d.]+)%"', split.group()) == [
        ("waiting", "75.0"),
        ("approved", "25.0"),
    ]
    legend = _text(re.search(r'<ul class="facts".*?</ul>', page, re.S).group())
    assert re.findall(r"(Waiting|Approved|Rejected) (\d+)% (\d+)", legend) == [
        ("Waiting", "75", "3"),
        ("Approved", "25", "1"),
        ("Rejected", "0", "0"),
    ]


def test_live_metrics_page_has_everything_the_script_looks_for(admin: TestClient) -> None:
    admin.get("/api/v1/nothing<here>", headers={"user-agent": "curl/8"})
    page = admin.get("/admin/analytics/metrics").text
    script = (SITES.parent / "js" / "admin-live-metrics.js").read_text(encoding="utf-8")

    ids = set(re.findall(r'(?:getElementById|field)\("([^"]+)"\)', script))
    assert {"live-api-metrics", "live-endpoint-rows", "live-total-10s", "players-coalesced-waiters"} <= ids
    assert [name for name in sorted(ids) if page.count(f'id="{name}"') != 1] == []

    roles = set(re.findall(r'data-role="(\w+)"', page))
    assert {"endpoint", "agent", "requestsLast10s", "requestsLast60s", "requestsToday", "totalSinceStart"} <= roles

    rows = re.search(r'<tbody id="live-endpoint-rows">.*?</tbody>', page, re.S).group()
    assert "nothing&lt;here&gt;" in rows
    assert "curl" in rows
    assert re.search(r"<noscript[^>]*>Live updates need JavaScript", page)
    assert re.search(r'<script src="/js/admin-live-metrics\.js\?v=[0-9a-f]{10}" defer></script>', page)


def test_live_metrics_page_shows_failed_sign_ins_and_the_monitoring_addresses(
    settings: TrainingHubSettings, admin: TestClient
) -> None:
    _log_action(settings, "auth.login.failed", 2)
    page = admin.get("/admin/analytics/metrics").text
    assert "Checks No alerts Audit log, last 15 minutes. Failed sign-ins 2" in _text(page)
    assert 'href="/api/v1/health"' in page
    assert 'href="/api/v1/metrics"' in page

    _log_action(settings, "auth.login.failed", settings.security_alert_failed_login_threshold)
    assert "Checks Alert Audit log" in _text(admin.get("/admin/analytics/metrics").text)


def test_live_metrics_say_when_the_marketguard_api_does_not_answer(settings: TrainingHubSettings) -> None:
    def warning(site: TrainingHubSettings, name: str) -> str:
        page = _signed_in(site, username=name, is_admin=True).get("/admin/analytics/metrics").text
        snapshot = json.loads(re.search(r"data-initial-snapshot='([^']*)'", page)[1])
        chip = re.search(r'<span class="chip chip-red" data-api-down( hidden)?>.*?</span>', page, re.S)
        assert "MarketGuard API: no answer" in chip[0]
        assert snapshot["apiAnswers"] is bool(chip[1])
        return chip[0]

    assert " hidden" in warning(settings, "one")
    # Nothing listens on this port.
    assert " hidden" not in warning(replace(settings, internal_api_metrics_url="http://127.0.0.1:9/metrics"), "two")


def _forms(page: str, action: str) -> list[str]:
    wanted = re.compile(rf'action="{re.escape(action)}(\?[^"]*)?"')
    return [form for form in re.findall(r"<form.*?</form>", page, re.S) if wanted.search(form)]


def _action(form: str) -> str:
    return html.unescape(re.search(r'action="([^"]+)"', form)[1])


def _hidden_fields(form: str) -> dict[str, str]:
    return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form))


def _access_switch(html: str, policy_key: str) -> tuple[str, dict[str, str]]:
    """What the switch shows and what it sends."""
    for form in _forms(html, "/admin/users/access-policy"):
        fields = _hidden_fields(form)
        if fields["policy_key"] == policy_key:
            return re.search(r'role="switch" aria-checked="(\w+)"', form)[1], fields
    raise AssertionError(f"No switch for {policy_key}")


@pytest.mark.parametrize(
    ("policy_key", "blocked", "allowed"),
    [
        ("disable_login_non_admin", "Members can no longer sign in and were signed out.", "Members can sign in again."),
        ("disable_signup", "New accounts can no longer be created.", "New accounts can be created again."),
    ],
)
def test_access_switches_are_on_while_something_is_allowed(
    settings: TrainingHubSettings, admin: TestClient, policy_key: str, blocked: str, allowed: str
) -> None:
    page = admin.get("/admin/users").text

    for shown, sent, message in [("true", "1", blocked), ("false", "0", allowed)]:
        checked, fields = _access_switch(page, policy_key)
        assert (checked, fields["enabled"]) == (shown, sent)

        page = admin.get(admin.post("/admin/users/access-policy", data=fields).headers["location"]).text

        assert message in page
        assert _admin_audit_logs(settings.database_path)[0]["details"] == message
        policies = _access_policies(settings.database_path)
        assert policies.pop(policy_key) is (sent == "1")
        assert not any(policies.values())

    assert _access_switch(page, policy_key)[0] == "true"


def _user_ids(settings: TrainingHubSettings) -> dict[str, int]:
    with sqlite3.connect(settings.database_path) as connection:
        rows = connection.execute("SELECT username, id FROM users").fetchall()
    return {row[0]: row[1] for row in rows}


def test_admins_cannot_change_their_own_role_or_delete_themselves(
    settings: TrainingHubSettings, admin: TestClient
) -> None:
    own_id = _user_ids(settings)["boss"]
    page = admin.get("/admin/users").text

    assert "This is you." in page
    assert not _forms(page, f"/admin/users/{own_id}/admin")
    assert not _forms(page, f"/admin/users/{own_id}/delete")

    token = {"csrf_token": admin.cookies[CSRF_COOKIE_NAME]}
    assert admin.post(f"/admin/users/{own_id}/admin", data={**token, "action": "revoke"}).status_code == 400
    assert admin.post(f"/admin/users/{own_id}/delete", data={**token, "confirm_delete": "yes"}).status_code == 400
    assert _user_ids(settings) == {"boss": own_id}


def test_the_admin_role_is_given_and_taken_away(
    settings: TrainingHubSettings, admin: TestClient, member: TestClient
) -> None:
    action = f"/admin/users/{_user_ids(settings)['mia']}/admin"
    page = admin.get("/admin/users").text

    for sent, message, audited in [
        ("grant", "The admin role was given.", "Granted admin to mia."),
        ("revoke", "The admin role was taken away.", "Revoked admin from mia."),
    ]:
        (form,) = _forms(page, action)
        assert _hidden_fields(form)["action"] == sent
        location = admin.post(action, data=_hidden_fields(form)).headers["location"]
        # The server logs addresses, so they must not name anybody.
        assert "mia" not in location
        page = admin.get(location).text
        assert message in page
        assert _admin_audit_logs(settings.database_path)[0]["details"] == audited

    assert member.get("/dashboard").headers["location"] == "/login"


def test_deleting_an_account_needs_the_tick(
    settings: TrainingHubSettings, admin: TestClient, member: TestClient
) -> None:
    assert _upload(member, _case("case-a", "hello"), _case("case-b", "hi")).status_code == 201
    action = f"/admin/users/{_user_ids(settings)['mia']}/delete"

    (form,) = _forms(admin.get("/admin/users").text, action)

    assert "mia@example.com and has 1 upload with 2 cases." in form
    assert '<input type="checkbox" name="confirm_delete" value="yes" required>' in form
    assert admin.post(action, data=_hidden_fields(form)).status_code == 400
    assert "mia" in _user_ids(settings)

    location = admin.post(action, data={**_hidden_fields(form), "confirm_delete": "yes"}).headers["location"]

    assert "mia" not in location
    assert "The account was deleted." in admin.get(location).text
    assert "mia" not in _user_ids(settings)


def test_an_account_with_a_running_export_cannot_be_deleted(
    settings: TrainingHubSettings, admin: TestClient, member: TestClient
) -> None:
    mia = _user_ids(settings)["mia"]
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            "INSERT INTO data_export_requests (created_at, user_id, requested_email, status) VALUES (?, ?, ?, ?)",
            ("2026-01-01T00:00:00Z", mia, "mia@example.com", "pending"),
        )
        connection.commit()

    response = _post(admin, f"/admin/users/{mia}/delete", confirm_delete="yes")

    assert response.status_code == 409
    assert "A data export of this account is still running. Try again when it is finished." in response.text
    assert "mia" in _user_ids(settings)


@pytest.mark.parametrize("smtp_host", ["", "smtp.example.com"])
def test_deleting_an_account_offers_an_email_only_if_it_can_be_sent(
    settings: TrainingHubSettings, smtp_host: str
) -> None:
    settings = replace(settings, smtp_host=smtp_host, smtp_from_email="hub@example.com")
    admin = _signed_in(settings, username="boss", is_admin=True)
    _signed_in(settings, username="mia", is_admin=False)

    (form,) = _forms(admin.get("/admin/users").text, f"/admin/users/{_user_ids(settings)['mia']}/delete")

    box = re.search(r'<input type="checkbox" name="notify_user_email" value="yes"[^>]*>', form)[0]
    assert ("disabled" in box) is not bool(smtp_host)
    assert ("Email is not set up on this server" in form) is not bool(smtp_host)


def test_user_list_names_the_roles(admin: TestClient, member: TestClient) -> None:
    rows = re.findall(r'<th scope="row">(\w+).*?<span class="chip .*?</svg>(\w+)', admin.get("/admin/users").text, re.S)

    assert dict(rows) == {"boss": "Admin", "mia": "Member"}


def test_user_list_shows_names_and_addresses_as_text(settings: TrainingHubSettings, admin: TestClient) -> None:
    _signed_in(settings, username="<b>mia</b>", is_admin=False)

    page = admin.get("/admin/users").text

    assert "<b>mia" not in page
    assert "&lt;b&gt;mia&lt;/b&gt;@<wbr>example.com" in page


def test_content_filter_rules_are_added_and_deleted(admin: TestClient) -> None:
    page = admin.get("/admin/scrub-rules").text
    (form,) = _forms(page, "/admin/scrub-rules")

    assert re.findall(r'<option value="(\w+)"', form) == ["exact", "starts_with", "contains", "ends_with"]
    assert '<option value="contains" selected>' in form
    assert 'name="pattern_text" maxlength="256"' in form
    assert "No rules yet" in page
    assert "0 of 200 rules" in page

    rule = {"pattern_text": "  <b>free</b> coins", "match_mode": "starts_with", "use_regex": "1"}
    response = admin.post("/admin/scrub-rules", data={**_hidden_fields(form), **rule}, follow_redirects=True)

    page = response.text
    assert "<code>  &lt;b&gt;free&lt;/b&gt; coins</code>" in page
    assert "Starts with" in page
    assert "1 of 200 rules" in page

    (form,) = _forms(page, "/admin/scrub-rules/1/delete")
    assert "Delete rule 1?" in form
    page = admin.post("/admin/scrub-rules/1/delete", data=_hidden_fields(form), follow_redirects=True).text
    assert "Rule deleted." in page
    assert "No rules yet" in page

    gone = admin.post("/admin/scrub-rules/1/delete", data=_hidden_fields(form))
    assert gone.status_code == 404
    assert "This rule does not exist any more." in gone.text


def test_a_refused_filter_rule_can_be_corrected(settings: TrainingHubSettings, admin: TestClient) -> None:
    rule = {"pattern_text": '(free "coins"', "match_mode": "ends_with", "use_regex": "1"}

    response = _post(admin, "/admin/scrub-rules", **rule)

    assert response.status_code == 400
    (form,) = _forms(response.text, "/admin/scrub-rules")
    field = re.search(r'<input id="pattern_text"[^>]*>', form)[0]
    assert 'value="(free &#34;coins&#34;"' in field
    assert 'aria-invalid="true"' in field and 'aria-describedby="pattern-error pattern-hint"' in field
    assert re.search(r'<p class="field-error" id="pattern-error" role="alert">This is not a valid expression: ', form)
    assert '<option value="ends_with" selected>' in form and form.count(" selected") == 1
    assert re.search(r'name="use_regex" value="1"[^>]* checked>', form)

    fresh = admin.get("/admin/scrub-rules").text
    assert "pattern-error" not in fresh and "aria-invalid" not in fresh and " checked>" not in fresh


def test_reasons_against_a_filter_rule_are_plain_sentences(settings: TrainingHubSettings, admin: TestClient) -> None:
    def refused(pattern: str, **fields: str) -> str:
        response = _post(admin, "/admin/scrub-rules", pattern_text=pattern, match_mode="contains", **fields)
        assert response.status_code == 400
        return re.search(r'id="pattern-error" role="alert">([^<]+)<', response.text)[1]

    assert refused("  ") == "Enter the text to look for."
    assert refused("x" * 257) == "The text can have up to 256 characters."
    assert refused("a\x01b") == "The text has characters that cannot be used."
    assert refused("x*", use_regex="1") == "This expression would match every text, even an empty one."
    assert "Rule added." in admin.get(
        _post(admin, "/admin/scrub-rules", pattern_text="spam", match_mode="contains").headers["location"]
    ).text
    assert refused("spam") == "Rule 1 already looks for this."


def test_content_filter_shows_what_was_held_back(settings: TrainingHubSettings, admin: TestClient) -> None:
    assert "/admin/quarantine/bundle" not in admin.get("/admin/scrub-rules").text

    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )
    _upload(admin, _case("case-a", "join discord.gg/x"), _case("case-b", "discord.gg"), _case("case-c", "hello"))

    page = admin.get("/admin/scrub-rules").text
    assert "<dt>cases</dt><dd>2</dd>" in page
    assert "<dt>file</dt><dd>1</dd>" in page
    assert 'href="/admin/quarantine/bundle"' in page


def test_content_filter_does_not_offer_more_rules_than_allowed(
    settings: TrainingHubSettings, admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rendering, "CONTENT_SCRUB_MAX_RULES", 1)
    _create_content_scrub_rule(
        settings.database_path, actor_user_id=1, pattern_text="discord.gg", match_mode="contains", use_regex=False
    )

    page = admin.get("/admin/scrub-rules").text

    assert not _forms(page, "/admin/scrub-rules")
    assert "You have reached the limit of 1 rules." in page
    assert _forms(page, "/admin/scrub-rules/1/delete")


def test_backup_from_the_system_page_can_be_restored_there(
    settings: TrainingHubSettings, admin: TestClient, member: TestClient
) -> None:
    page = admin.get("/admin/system").text
    (create,) = _forms(page, "/admin/backups/create")
    (restore,) = _forms(page, "/admin/backups/restore")
    assert 'enctype="multipart/form-data"' in restore
    assert 'name="backup_file" accept=".tar,.tar.gz,.tgz,application/gzip"' in restore

    backup = admin.post("/admin/backups/create", data=_hidden_fields(create)).content
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute("UPDATE users SET username = 'renamed' WHERE username = 'mia'")
        connection.commit()

    response = admin.post(
        "/admin/backups/restore", data=_hidden_fields(restore), files={"backup_file": ("backup.tar.gz", backup)}
    )

    assert "The backup was restored." in admin.get(response.headers["location"]).text
    assert "mia" in _user_ids(settings)


def test_retention_names_the_limits_before_it_deletes(settings: TrainingHubSettings) -> None:
    settings = replace(
        settings,
        retention_uploads_days=1,
        retention_bundles_days=22,
        retention_audit_logs_days=33,
        retention_sessions_days=44,
        retention_backups_days=55,
        retention_password_reset_days=66,
        retention_rate_limit_days=77,
    )
    admin = _signed_in(settings, username="boss", is_admin=True)

    for page in ("/admin", "/admin/system"):
        (form,) = _forms(admin.get(page).text, "/admin/retention/run")
        assert dict(re.findall(r"<dt>([^<]+)</dt><dd>(\d+ days?)</dd>", form)) == {
            "Uploaded files": "1 day",
            "Training runs and bundles": "22 days",
            "Audit log entries": "33 days",
            "Ended sessions": "44 days",
            "Leftover backup files": "55 days",
            "Codes and links for signing in": "66 days",
            "Counters for rate limits": "77 days",
        }
    assert admin.post("/admin/retention/run", data=_hidden_fields(form)).status_code == 303
    assert _admin_audit_logs(settings.database_path)[0]["action"] == "retention.cleanup.completed"


def test_retention_says_what_it_deleted(settings: TrainingHubSettings, admin: TestClient, member: TestClient) -> None:
    def run() -> str:
        return admin.get(_post(admin, "/admin/retention/run").headers["location"]).text

    assert "No uploads, bundles, sessions, backups or audit log entries were old enough to delete." in run()

    _upload(member, _case("case-a", "hello"))
    _upload(member, _case("case-b", "hello"))
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute("UPDATE uploads SET created_at = '2020-01-01T00:00:00Z'")
        connection.execute("UPDATE sessions SET revoked_at = '2020-01-01T00:00:00Z' WHERE user_id = 2")
        connection.commit()

    assert "Old data deleted: 2 uploads, 1 session." in run()
    # The audit log has every number.
    details = _admin_audit_logs(settings.database_path)[0]["details"]
    assert "Sessions: 1," in details and "Uploads: 2, Bundles: 0" in details and "Rate-limit rows: 0" in details


def test_audit_log_shows_text_as_text_and_leaves_no_gaps(settings: TrainingHubSettings, admin: TestClient) -> None:
    with sqlite3.connect(settings.database_path) as connection:
        for entry in [
            ("2026-01-02T03:04:05Z", 1, "user.admin.grant", "data_export_request", 7, "<b>x</b>", "2001:db8::1", "<i>"),
            ("2026-01-01T03:04:05Z", None, "security.alert.raised", "", None, "", "", ""),
        ]:
            connection.execute(
                """
                INSERT INTO audit_logs (
                    created_at, actor_user_id, action, target_type, target_id, details, source_ip, user_agent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                entry,
            )
        connection.commit()

    page = admin.get("/admin/system").text

    full, empty = (" ".join(re.sub(r"<[^>]+>", " ", row).split()) for row in re.findall(r"<tr>.*?</tr>", page, re.S)[1:])
    assert full == (
        "1 2 Jan 2026 03:04:05 boss User admin grant 2 Jan 2026, 03:04:05 UTC, boss &lt;b&gt;x&lt;/b&gt; "
        "No. 1, target: data export request 7, IP: 2001:db8::1 &lt;i&gt; Data export request 7 2001:db8::1"
    )
    assert empty == "2 1 Jan 2026 03:04:05 Unknown Security alert raised 1 Jan 2026, 03:04:05 UTC, Unknown No. 2 - -"


def test_audit_log_says_when_it_is_empty_or_not_complete(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "No entries yet." in admin.get("/admin/system").text

    _upload(admin, _case("case-a", "hello"))
    _upload(admin, _case("case-b", "hello"))
    page = admin.get("/admin/system").text
    assert "2 in total" in page
    assert "entries are listed" not in page

    all_entries = rendering._admin_audit_logs
    monkeypatch.setattr(rendering, "_admin_audit_logs", lambda database_path: all_entries(database_path, limit=1))
    assert "Only the newest 1 entries are listed." in admin.get("/admin/system").text


@pytest.mark.parametrize("path", ["/legal-notice", "/privacy"])
def test_legal_pages_keep_the_outside_look_when_signed_in(path: str, visitor: TestClient, member: TestClient) -> None:
    for client in (visitor, member):
        page = client.get(path)
        assert page.status_code == 200
        assert '<div class="outside">' in page.text
        assert page.text.count("<h1") == 1


def test_legal_pages_warn_while_operator_details_are_missing(settings: TrainingHubSettings, visitor: TestClient) -> None:
    filled_in = replace(
        settings,
        site_operator_name="Example Operator",
        site_postal_address="Example Street 1",
        site_contact_channel="contact@example.com",
    )
    complete = TestClient(create_training_hub_app(filled_in))

    for path in ("/legal-notice", "/privacy"):
        assert "No operator name is configured." in visitor.get(path).text
        assert "Compliance Warning" not in complete.get(path).text
        assert "Example Operator" in complete.get(path).text


def test_privacy_notice_lists_every_section_in_its_contents(visitor: TestClient) -> None:
    page = visitor.get("/privacy").text

    contents = re.findall(r'<li><a href="#([^"]+)">([^<]+)</a></li>', page)

    assert contents
    assert contents == re.findall(r'<h2(?: id="([^"]+)")?>([^<]+)</h2>', page)


def test_privacy_notice_says_whether_emails_are_sent(settings: TrainingHubSettings, visitor: TestClient) -> None:
    with_mail = replace(settings, smtp_host="smtp.example.com", smtp_from_email="hub@example.com")
    page = TestClient(create_training_hub_app(with_mail)).get("/privacy").text

    assert "smtp.example.com" in page
    assert "Authenticated users can request an email export of their account data from the dashboard." in page
    assert "Transactional email delivery is not enabled in this configuration." not in page
    assert "Transactional email delivery is not enabled in this configuration." in visitor.get("/privacy").text
