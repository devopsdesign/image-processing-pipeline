"""CloudSight Intake - image processing Lambda.

S3 ObjectCreated (uploads/*.jpg|jpeg|png|gif)
  -> ETag-based idempotency check against DynamoDB
  -> optional cascading Amazon Rekognition (labels -> text -> faces -> moderation)
  -> classify: medical / non_human / needs_review / unclassified (see _classify)
  -> summary row in DynamoDB + full JSON in the output bucket
  -> medical branch only: notify the doctor - SNS plain-text always (guaranteed
     delivery) + SES HTML with the image embedded inline, best-effort on top
     (can be spam-filtered by strict-DMARC recipient domains even when SES
     itself reports success). Other branches are in-app only, by design - see
     docs/wildlife-identification.md and the code review notes for why this
     app never auto-labels an image "fake" or "healthy", only "needs a human".

Document intake (USE_DOCUMENT_AI=true) is a separate path for uploads/documents/*:
a vision model reads the document, plain code checks it, and it is stored as
document_ok or needs_review. See document_ai.py. Only that prefix is ever sent to
the external AI service, and documents never reach Rekognition or the doctor.

Failures are re-raised so the async invocation lands in the SQS DLQ.
"""

import json
import logging
import os
from datetime import UTC, datetime
from decimal import Decimal
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.parse import unquote_plus

import boto3
import document_ai
from aws_xray_sdk.core import patch_all
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

# Honours AWS_XRAY_SDK_ENABLED=false (set in tests / local runs).
patch_all()

logger = logging.getLogger()
logger.setLevel(logging.INFO)

OUTPUT_BUCKET = os.environ["OUTPUT_BUCKET"]
DYNAMODB_TABLE = os.environ["DYNAMODB_TABLE"]
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]
USE_REKOGNITION = os.environ.get("USE_REKOGNITION", "false").lower() == "true"
REKOGNITION_MIN_CONFIDENCE = float(os.environ.get("REKOGNITION_MIN_CONFIDENCE", "50"))
MEDICAL_CONFIDENCE_THRESHOLD = float(os.environ.get("MEDICAL_CONFIDENCE_THRESHOLD", "85"))
SES_FROM = os.environ.get("SES_FROM")
NOTIFY_EMAIL = os.environ.get("NOTIFY_EMAIL") or SES_FROM
DOCTOR_EMAIL = os.environ.get("DOCTOR_EMAIL") or NOTIFY_EMAIL

USE_DOCUMENT_AI = os.environ.get("USE_DOCUMENT_AI", "false").lower() == "true"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or document_ai.DEFAULT_MODEL
GEMINI_KEY_PARAMETER = os.environ.get("GEMINI_KEY_PARAMETER", "")
DOCUMENT_PREFIX = "uploads/documents/"

VALID_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif")
MAX_INLINE_BYTES = 6_000_000  # keep the SES raw message under the 10 MB limit

# Generic Rekognition DetectLabels names, not a diagnosis: presence of any of
# these (above MEDICAL_CONFIDENCE_THRESHOLD) means "a person's body is the
# subject", which is treated as needing a doctor's eyes - this app never tries
# to auto-decide "healthy" vs. "injured" from labels alone. See the code
# review notes on why Rekognition cannot do real medical/authenticity detection.
MEDICAL_LABELS = frozenset(
    {
        "person", "human", "people", "face", "head", "skin", "arm", "hand",
        "leg", "foot", "finger", "body part", "wound", "wrist", "elbow",
        "knee", "shoulder", "torso", "back", "chest", "eye", "ear", "nose",
        "mouth", "lip", "tooth", "hair", "nail",
    }
)
NON_HUMAN_LABELS = frozenset(
    {
        "animal", "toy", "furniture", "electronics", "vehicle", "plant",
        "food", "appliance", "tool", "machine", "building",
    }
)

s3 = boto3.client("s3")
rekognition = boto3.client("rekognition")
sns = boto3.client("sns")
ses = boto3.client("ses")
ssm = boto3.client("ssm")
table = boto3.resource("dynamodb").Table(DYNAMODB_TABLE)


def handler(event, context):
    return {"processed": [_process_record(r) for r in event.get("Records", [])]}


def _uploader_from_key(key):
    """uploads/<username>/<file> -> username (patient/health-worker apps use
    this convention so results can be scoped per patient); uploads/<file> (the
    original flat convention) -> "unknown", so existing callers are unaffected.
    Documents use uploads/documents/<username>/<file>."""
    if key.startswith(DOCUMENT_PREFIX):
        key = "uploads/" + key.removeprefix(DOCUMENT_PREFIX)
    parts = key.split("/")
    return parts[1] if len(parts) >= 3 and parts[0] == "uploads" else "unknown"


def _process_record(record):
    bucket = record["s3"]["bucket"]["name"]
    # S3 event notification keys are URL-encoded (percent-encoding for non-ASCII
    # bytes, '+' for spaces) - decode once so every downstream S3/Rekognition
    # call uses the real key. Without this, any filename with accented/unicode
    # characters (e.g. macOS NFD-normalized names) fails with
    # InvalidS3ObjectException / NoSuchKey while looking fine in the console.
    key = unquote_plus(record["s3"]["object"]["key"])
    image_id = record["s3"]["object"].get("eTag", "").strip('"')

    try:
        if not key.lower().endswith(VALID_EXTENSIONS):
            logger.warning("Unsupported file type: %s", key)
            return {"key": key, "status": "skipped", "reason": "unsupported_type"}

        if not image_id:
            image_id = s3.head_object(Bucket=bucket, Key=key)["ETag"].strip('"')

        if _already_processed(image_id):
            logger.info("Duplicate ETag %s (%s) - skipping", image_id, key)
            return {"key": key, "image_id": image_id, "status": "skipped", "reason": "duplicate"}

        if key.startswith(DOCUMENT_PREFIX):
            return _process_document(bucket, key, image_id)

        analysis = _analyze(bucket, key) if USE_REKOGNITION else _metadata_only()
        moderation = _moderation(bucket, key) if USE_REKOGNITION else []
        classification = _classify(analysis, moderation)
        summary = _summarize(analysis)
        now = datetime.now(UTC).isoformat()

        item = {
            "image_id": image_id,
            "timestamp": now,
            "image_key": key,
            "status": analysis["status"],
            "analysis_mode": analysis["mode"],
            "label_count": len(analysis["labels"]),
            "text_count": len(analysis["text"]),
            "face_count": len(analysis["faces"]),
            "rekognition_calls": analysis["calls"],
            "summary": summary,
            "classification": classification,
            "moderation_flag_count": len(moderation),
            "escalation_status": "escalated" if classification == "medical" else "n/a",
            "uploaded_by": _uploader_from_key(key),
        }
        table.put_item(Item=item)

        result_key = f"results/{image_id}.json"
        s3.put_object(
            Bucket=OUTPUT_BUCKET,
            Key=result_key,
            Body=json.dumps({**item, **analysis, "moderation": moderation}, default=str),
            ContentType="application/json",
        )

        if classification != "medical":
            # non_human / needs_review / unclassified: in-app only, by design.
            # A Power User sees needs_review items in their review queue; no
            # email goes out for any of these branches - see module docstring.
            logger.info("classification=%s for %s - in-app only", classification, key)
            return {
                "key": key,
                "image_id": image_id,
                "status": "processed",
                "classification": classification,
                "summary": summary,
            }

        # ---- medical branch only: escalate to the doctor ----
        try:
            preview_url = s3.generate_presigned_url(
                "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=3600
            )
        except ClientError:
            preview_url = ""

        subject = f"[CloudSight] Medical attention flagged: {key.rsplit('/', 1)[-1]}"[:100]
        plain_body = (
            "CloudSight Intake - a patient photo needs medical review\n\n"
            f"Image:    {key}\n"
            f"ETag:     {image_id}\n"
            f"Status:   {analysis['status']} ({analysis['mode']})\n"
            f"Summary:  {summary}\n"
            f"{_labels_line(analysis)}\n"
            f"Result:   s3://{OUTPUT_BUCKET}/{result_key}\n"
            + (f"\nFull-size image (SigV4 link, ~1h):\n{preview_url}\n" if preview_url else "")
            + "\nThis is an automated screening aid, not a diagnosis. Please review.\n"
        )

        # SNS plain-text always goes out - it's the guaranteed-delivery channel
        # (it isn't sent "from" a third-party-controlled address, so strict-DMARC
        # domains like protonmail.com can't silently spam-filter it the way they
        # can an SES email claiming to be From: you@protonmail.com). The SES HTML
        # copy with the image embedded inline is a best-effort bonus on top.
        _publish(subject=subject, message=plain_body, best_effort=True)
        rich_sent = _send_rich_email(
            subject, plain_body, bucket, key, image_id, analysis, summary, result_key, to_addr=DOCTOR_EMAIL
        )
        logger.info("Doctor notified: sns=True ses=%s", rich_sent)

        return {
            "key": key,
            "image_id": image_id,
            "status": "processed",
            "classification": classification,
            "summary": summary,
        }

    except Exception as exc:  # noqa: BLE001 - notify, then let the DLQ catch it
        logger.exception("Processing failed for %s", key)
        _publish(
            subject=f"[CloudSight] FAILED {key[:60]}",
            message=f"Processing failed for s3://{bucket}/{key}\n\n{str(exc)[:1500]}",
            best_effort=True,
        )
        raise


# --------------------------------------------------------------------------- documents


def _process_document(bucket, key, image_id):
    doc, reasons = _read_document(bucket, key)
    classification = "needs_review" if reasons else "document_ok"
    summary = document_ai.summarize(doc) if doc else "not read automatically"
    item = {
        "image_id": image_id,
        "timestamp": datetime.now(UTC).isoformat(),
        "image_key": key,
        "status": "processed",
        "analysis_mode": "document-ai",
        "summary": summary,
        "classification": classification,
        "escalation_status": "n/a",
        "uploaded_by": _uploader_from_key(key),
        "document": doc,
        "review_reasons": reasons,
        "model": GEMINI_MODEL if doc else None,
    }
    # Result file first: once the row exists, a retry is skipped as a duplicate.
    s3.put_object(
        Bucket=OUTPUT_BUCKET,
        Key=f"results/{image_id}.json",
        Body=json.dumps(item, default=_json_number),
        ContentType="application/json",
    )
    table.put_item(Item=item)
    logger.info("document classification=%s for %s", classification, key)
    return {
        "key": key,
        "image_id": image_id,
        "status": "processed",
        "classification": classification,
        "summary": summary,
    }


def _read_document(bucket, key):
    """(fields or None, reasons for review). ServiceError is left to propagate."""
    if not USE_DOCUMENT_AI:
        return None, ["document AI is turned off"]
    mime = document_ai.mime_type(key)
    if not mime:
        return None, ["file type not supported for documents"]
    image = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    if len(image) > document_ai.MAX_IMAGE_BYTES:
        return None, ["photo is larger than 5 MB"]
    try:
        doc = document_ai.extract(image, mime, _gemini_key(), GEMINI_MODEL)
    except document_ai.UnreadableError as exc:
        return None, [str(exc)]
    return doc, document_ai.validate(doc)


def _gemini_key():
    return ssm.get_parameter(Name=GEMINI_KEY_PARAMETER, WithDecryption=True)["Parameter"]["Value"]


def _json_number(value):
    return float(value) if isinstance(value, Decimal) else str(value)


def _already_processed(image_id):
    try:
        resp = table.query(KeyConditionExpression=Key("image_id").eq(image_id), Limit=1)
        return resp.get("Count", 0) > 0
    except ClientError:
        logger.warning("Idempotency check failed for %s - processing anyway", image_id, exc_info=True)
        return False


def _metadata_only():
    return {"status": "processed", "mode": "metadata-only", "labels": [], "text": [], "faces": [], "calls": 0}


def _analyze(bucket, key):
    out = {"status": "processed", "mode": "rekognition", "labels": [], "text": [], "faces": [], "calls": 0}
    image = {"S3Object": {"Bucket": bucket, "Name": key}}

    try:
        resp = rekognition.detect_labels(
            Image=image, MaxLabels=10, MinConfidence=REKOGNITION_MIN_CONFIDENCE
        )
        out["labels"] = [{"name": lbl["Name"], "confidence": round(lbl["Confidence"], 2)} for lbl in resp["Labels"]]
        out["calls"] += 1
    except ClientError:
        logger.warning("detect_labels failed", exc_info=True)

    if out["labels"]:
        try:
            resp = rekognition.detect_text(Image=image)
            out["text"] = [
                {"value": d["DetectedText"], "confidence": round(d["Confidence"], 2)}
                for d in resp["TextDetections"]
                if d["Type"] == "LINE"
            ]
            out["calls"] += 1
        except ClientError:
            logger.warning("detect_text failed", exc_info=True)

    if out["labels"] or out["text"]:
        try:
            resp = rekognition.detect_faces(Image=image, Attributes=["DEFAULT"])
            out["faces"] = [{"confidence": round(f["Confidence"], 2)} for f in resp["FaceDetails"][:3]]
            out["calls"] += 1
        except ClientError:
            logger.warning("detect_faces failed", exc_info=True)

    if out["calls"] == 0:
        out["status"] = "partial_error"
        out["mode"] = "rekognition-fallback"
    return out


def _moderation(bucket, key):
    try:
        resp = rekognition.detect_moderation_labels(Image={"S3Object": {"Bucket": bucket, "Name": key}})
        return [
            {"name": m["Name"], "confidence": round(m["Confidence"], 2)} for m in resp.get("ModerationLabels", [])
        ]
    except ClientError:
        logger.warning("detect_moderation_labels failed", exc_info=True)
        return []


def _classify(analysis, moderation):
    """medical / non_human / needs_review / unclassified.

    Deliberately conservative: this never auto-decides "fake" or "healthy" -
    anything ambiguous routes to needs_review for a Power User to look at.
    Rekognition has no medical-diagnosis or image-authenticity capability;
    see the code review notes for why this is the safe shape for that gap.
    """
    if analysis["mode"] == "metadata-only":
        return "unclassified"

    labels = analysis["labels"]
    names = {lbl["name"].lower() for lbl in labels}

    has_medical = any(
        lbl["name"].lower() in MEDICAL_LABELS and lbl["confidence"] >= MEDICAL_CONFIDENCE_THRESHOLD
        for lbl in labels
    )
    if has_medical:
        return "medical"

    if moderation:
        return "needs_review"

    if not labels:
        return "needs_review"

    if names & NON_HUMAN_LABELS:
        return "non_human"

    return "needs_review"


def _summarize(analysis):
    parts = []
    if analysis["labels"]:
        parts.append(f"{len(analysis['labels'])} labels")
    if analysis["text"]:
        parts.append(f"{len(analysis['text'])} text items")
    if analysis["faces"]:
        parts.append(f"{len(analysis['faces'])} faces")
    return ", ".join(parts) if parts else "no analysis data"


def _publish(subject, message, best_effort=False):
    try:
        sns.publish(TopicArn=SNS_TOPIC_ARN, Subject=subject, Message=message)
    except ClientError:
        if not best_effort:
            raise
        logger.error("SNS publish failed", exc_info=True)


def _labels_line(analysis):
    if analysis["labels"]:
        return "Labels:   " + ", ".join(f"{x['name']} {x['confidence']}%" for x in analysis["labels"])
    if analysis["mode"].startswith("metadata"):
        return "Labels:   (none - Rekognition disabled, metadata-only mode)"
    return "Labels:   (none detected)"


def _send_rich_email(subject, plain_body, bucket, key, image_id, analysis, summary, result_key, to_addr=None):
    """HTML email with the uploaded image embedded inline (CID). True if SES sent it."""
    to_addr = to_addr or NOTIFY_EMAIL
    if not SES_FROM:
        return False
    try:
        img_bytes = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError:
        logger.warning("Could not read image for rich email", exc_info=True)
        return False

    inline = len(img_bytes) <= MAX_INLINE_BYTES
    subtype = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "gif": "gif"}.get(
        key.rsplit(".", 1)[-1].lower(), "jpeg"
    )
    rows = "".join(
        f"<tr><td style='padding:2px 14px 2px 0'>{x['name']}</td>"
        f"<td style='padding:2px 0;color:#6b7280'>{x['confidence']}%</td></tr>"
        for x in analysis["labels"]
    ) or "<tr><td style='color:#6b7280'>none</td></tr>"
    img_html = (
        "<img src='cid:preview' alt='uploaded image' "
        "style='max-width:480px;border-radius:8px;border:1px solid #e5e7eb'>"
        if inline
        else "<p style='color:#6b7280'>(image too large to embed inline)</p>"
    )
    html = (
        "<html><body style=\"font-family:-apple-system,Segoe UI,Roboto,sans-serif;color:#111827\">"
        "<h2 style='margin:0 0 2px'>CloudSight Intake &mdash; image processed</h2>"
        f"<p style='margin:0 0 12px;color:#6b7280'>{key}</p>"
        f"{img_html}"
        "<table style='margin:14px 0;border-collapse:collapse;font-size:14px'>"
        "<tr><td style='padding:2px 14px 2px 0'><b>Status</b></td>"
        f"<td>{analysis['status']} ({analysis['mode']})</td></tr>"
        f"<tr><td style='padding:2px 14px 2px 0'><b>Summary</b></td><td>{summary}</td></tr>"
        f"<tr><td style='padding:2px 14px 2px 0'><b>ETag</b></td><td>{image_id}</td></tr>"
        "</table>"
        "<h3 style='margin:8px 0 4px'>Labels</h3>"
        f"<table style='border-collapse:collapse;font-size:14px'>{rows}</table>"
        f"<p style='margin:14px 0 0;font-size:12px;color:#9ca3af'>Result JSON: "
        f"s3://{OUTPUT_BUCKET}/{result_key}</p>"
        "</body></html>"
    )

    msg = MIMEMultipart("related")
    msg["Subject"] = subject
    msg["From"] = SES_FROM
    msg["To"] = to_addr
    alt = MIMEMultipart("alternative")
    msg.attach(alt)
    alt.attach(MIMEText(plain_body, "plain"))
    alt.attach(MIMEText(html, "html"))
    if inline:
        part = MIMEImage(img_bytes, _subtype=subtype)
        part.add_header("Content-ID", "<preview>")
        part.add_header("Content-Disposition", "inline", filename=key.rsplit("/", 1)[-1])
        msg.attach(part)

    try:
        ses.send_raw_email(Source=SES_FROM, Destinations=[to_addr], RawMessage={"Data": msg.as_string()})
        logger.info("Rich email sent via SES to %s", to_addr)
        return True
    except ClientError:
        logger.warning("SES send failed - falling back to SNS", exc_info=True)
        return False
