import io
import json
import urllib.error
from datetime import date
from decimal import Decimal

import boto3
import document_ai
import pytest
from moto import mock_aws
from test_handler import REGION, _event, _load, _provision

TODAY = date(2026, 12, 23)
GOOD = {
    "doc_type": "receipt",
    "business_name": "Papelería Luna de Papel",
    "date": "2026-03-05",
    "currency": "MXN",
    "category": "supplies",
    "items": [
        {"description": "Cuaderno", "quantity": 2, "amount": 60.0},
        {"description": "Plumas", "quantity": 1, "amount": 40.0},
    ],
    "subtotal": 100.0,
    "tax": 16.0,
    "total": 116.0,
    "total_as_printed": "$116.00",
    "unclear_fields": [],
    "reason": "Says nota de venta.",
}


def _answer(fields, **candidate):
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(fields)}]}, "finishReason": "STOP", **candidate}]}


def _doc(**changes):
    return document_ai._parse(_answer({**GOOD, **changes}))


# --------------------------------------------------------------------------- checks


def test_good_document_is_accepted():
    assert document_ai.validate(_doc(), TODAY) == []


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"doc_type": "other"}, "not recognized"),
        ({"business_name": " "}, "business name not found"),
        ({"date": None}, "date not found"),
        ({"date": "2026-02-30"}, "not a real date"),
        ({"date": "2027-03-05"}, "in the future"),
        ({"total": None}, "total not found"),
        ({"total": -116}, "not a positive amount"),
        ({"total": 1.0}, "does not match the text"),
        ({"total_as_printed": None}, "does not match the text"),
        ({"subtotal": 90.0}, "does not equal total"),
        ({"currency": "other"}, "currency"),
        ({"items": [{"description": "Cuaderno", "quantity": 2, "amount": 75.0}]}, "line items do not add up"),
        ({"unclear_fields": ["date"]}, "hard to read: date"),
    ],
)
def test_doubtful_documents_need_a_person(changes, reason):
    assert any(reason in r for r in document_ai.validate(_doc(**changes), TODAY))


def test_items_without_amounts_are_not_added_up():
    doc = _doc(items=[{"description": "Cuaderno", "quantity": 2, "amount": None}], category="made up")
    assert document_ai.validate(doc, TODAY) == []
    assert doc["category"] == "other"


def test_items_are_cleaned_and_capped():
    doc = _doc(items=[{"description": 5, "amount": "x"}, "junk"] + [{"description": "a"}] * 60)
    assert doc["items"][0] == {"description": "5", "quantity": None, "amount": None}
    assert len(doc["items"]) == document_ai.MAX_ITEMS


def test_work_order_may_have_no_price_yet():
    doc = _doc(doc_type="work_order", subtotal=None, tax=None, total=None, total_as_printed=None)
    assert document_ai.validate(doc, TODAY) == []


@pytest.mark.parametrize(
    ("text", "amount"),
    [("$1,234.50 MXN", "1234.50"), ("350", "350"), ("", None), (None, None), ("$10.00 / $20.00", None)],
)
def test_parse_amount(text, amount):
    assert document_ai.parse_amount(text) == (Decimal(amount) if amount else None)


# --------------------------------------------------------------------------- AI answers


def test_unexpected_types_and_fields_are_dropped():
    doc = _doc(total="116", date=5, doc_type="invoice", unclear_fields=["made_up"], extra="x")
    assert (doc["total"], doc["date"], doc["doc_type"], doc["unclear_fields"]) == (None, None, "other", [])
    assert set(doc) == set(document_ai.SCHEMA["properties"])


@pytest.mark.parametrize(
    "response",
    [
        {"promptFeedback": {"blockReason": "SAFETY"}},
        _answer(GOOD, finishReason="MAX_TOKENS"),
        {"candidates": [{"content": {"parts": [{"text": "{not json"}]}}]},
        _answer([1, 2]),
    ],
)
def test_unusable_answers_are_unreadable(response):
    with pytest.raises(document_ai.UnreadableError):
        document_ai._parse(response)


def test_request_shape_and_key_stays_out_of_the_url(monkeypatch):
    sent = {}

    def fake_urlopen(request, timeout):
        sent["request"] = request
        return io.BytesIO(json.dumps(_answer(GOOD)).encode())

    monkeypatch.setattr(document_ai.urllib.request, "urlopen", fake_urlopen)
    doc = document_ai.extract(b"img", "image/png", "secret-key")

    request = sent["request"]
    assert doc["total"] == Decimal("116.0")
    assert "secret-key" not in request.full_url
    assert request.get_header("X-goog-api-key") == "secret-key"
    assert json.loads(request.data)["contents"][0]["parts"][0]["inlineData"]["mimeType"] == "image/png"


def test_http_error_is_a_service_error_without_the_key(monkeypatch):
    def quota(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 429, "Too Many", {}, io.BytesIO(b"quota exceeded"))

    monkeypatch.setattr(document_ai.urllib.request, "urlopen", quota)
    with pytest.raises(document_ai.ServiceError, match="429") as caught:
        document_ai.extract(b"img", "image/png", "secret-key")
    assert "secret-key" not in str(caught.value)


# --------------------------------------------------------------------------- handler

KEY = "uploads/documents/ana@example.com/nota.png"


@pytest.fixture
def index_docs(monkeypatch):
    monkeypatch.setenv("USE_DOCUMENT_AI", "true")
    monkeypatch.setenv("GEMINI_KEY_PARAMETER", "/t/key")
    with mock_aws():
        _provision(with_ses=True)
        boto3.client("ssm", region_name=REGION).put_parameter(Name="/t/key", Value="k", Type="SecureString")
        boto3.client("s3", region_name=REGION).put_object(Bucket="in-bucket", Key=KEY, Body=b"png")
        # Rekognition on as well: documents must still never reach it.
        idx = _load(monkeypatch, with_ses=True, use_rekognition=True)

        def forbidden(**_):
            raise AssertionError("a document was sent to Rekognition")

        monkeypatch.setattr(idx.rekognition, "detect_labels", forbidden)
        yield idx


def _row(index):
    return index.table.scan()["Items"][0]


def test_accepted_document_is_stored_and_nobody_is_emailed(index_docs, monkeypatch):
    calls = []
    monkeypatch.setattr(document_ai, "_post", lambda body, key, model: calls.append(key) or _answer(GOOD))

    result = index_docs.handler(_event(key=KEY), None)["processed"][0]

    assert result["classification"] == "document_ok"
    assert calls == ["k"]
    row = _row(index_docs)
    assert row["document"]["total"] == Decimal("116.0")
    assert row["uploaded_by"] == "ana@example.com"
    saved = boto3.client("s3", region_name=REGION).get_object(Bucket="out-bucket", Key="results/deadbeef.json")
    assert json.loads(saved["Body"].read())["document"]["total"] == 116.0
    assert boto3.client("ses", region_name=REGION).get_send_quota()["SentLast24Hours"] == 0


def test_doubtful_and_unreadable_documents_go_to_review(index_docs, monkeypatch):
    monkeypatch.setattr(document_ai, "_post", lambda *_: _answer({**GOOD, "total": 999.0}))
    assert index_docs.handler(_event(key=KEY), None)["processed"][0]["classification"] == "needs_review"

    monkeypatch.setattr(document_ai, "_post", lambda *_: {})
    result = index_docs.handler(_event(key=KEY, etag="other"), None)["processed"][0]
    assert result["classification"] == "needs_review"


def test_service_error_is_raised_and_leaves_no_row_so_a_retry_works(index_docs, monkeypatch):
    def down(*_):
        raise document_ai.ServiceError("HTTP 429")

    monkeypatch.setattr(document_ai, "_post", down)
    with pytest.raises(document_ai.ServiceError):
        index_docs.handler(_event(key=KEY), None)

    monkeypatch.setattr(document_ai, "_post", lambda *_: _answer(GOOD))
    assert index_docs.handler(_event(key=KEY), None)["processed"][0]["classification"] == "document_ok"


def test_health_photos_never_reach_the_ai_service(index_docs, monkeypatch):
    def forbidden(*_):
        raise AssertionError("a health photo was sent to the AI service")

    monkeypatch.setattr(document_ai, "_post", forbidden)
    monkeypatch.setattr(index_docs.rekognition, "detect_labels", lambda **_: {"Labels": []})
    monkeypatch.setattr(index_docs.rekognition, "detect_moderation_labels", lambda **_: {"ModerationLabels": []})
    result = index_docs.handler(_event(key="uploads/ana@example.com/skin.jpg"), None)["processed"][0]
    assert result["classification"] == "needs_review"


def test_switched_off_makes_no_call(index_docs, monkeypatch):
    monkeypatch.setattr(index_docs, "USE_DOCUMENT_AI", False)
    monkeypatch.setattr(document_ai, "_post", lambda *_: pytest.fail("called"))
    assert index_docs.handler(_event(key=KEY), None)["processed"][0]["classification"] == "needs_review"
    assert _row(index_docs)["review_reasons"] == ["document AI is turned off"]
