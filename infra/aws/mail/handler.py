"""Hands one received email to the app (ADR 0028). Runs as a Lambda function and uses only what Lambda comes with.

SES stores the mail in S3 and puts a note on a queue. This reads the mail here, away from the database, and posts its
plain text to the app, signed. PDF and Word files go along unopened, for the app to read in a process of their own.
Anything but a 2xx answer raises, and the queue brings the note back later.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.request
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser

MAX_TEXT = 100_000  # more than the app takes, so it can tell that a mail was too long
MAX_FILES = 5
MAX_FILE_BYTES = 5_000_000  # all of a mail's files together
READABLE = {"application/pdf", "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
_key = None         # kept while this copy of the function lives


class _Text(HTMLParser):
    SKIP = {"script", "style", "head", "title"}
    BREAK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skipping = [], 0

    def handle_starttag(self, tag, attrs):
        self.skipping += tag in self.SKIP
        self.out.append("\n" if tag in self.BREAK else " " if tag in {"td", "th"} else "")

    def handle_endtag(self, tag):
        self.skipping = max(0, self.skipping - (tag in self.SKIP))
        self.out.append("\n" if tag in self.BREAK else "")

    def handle_data(self, data):
        if not self.skipping:
            self.out.append(re.sub(r"\s+", " ", data))


def html_text(html: str) -> str:
    reader = _Text()
    reader.feed(html)
    reader.close()
    lines = [" ".join(line.split()) for line in "".join(reader.out).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _files(mail) -> list[dict]:
    """Its PDF and Word files, also those inside a forwarded mail. Any past the limits go without their data."""
    files, size = [], 0
    for part in mail.walk():
        name = str(part.get_filename() or part.get_content_type())[:200]
        if part.is_multipart() or not (part.get_content_type() in READABLE
                                       or name.lower().endswith((".pdf", ".docx", ".doc"))):
            continue
        data = part.get_payload(decode=True) or b""
        fits = len(files) < MAX_FILES and size + len(data) <= MAX_FILE_BYTES
        size += len(data) if fits else 0
        files.append({"name": name, "data": base64.b64encode(data).decode() if fits else ""})
    return files[:20]


def read_mail(raw: bytes) -> dict:
    """What the app needs from a raw email. One that can't be read comes back empty, and a person will see it."""
    out = {"message_id": "", "sender": "", "subject": "", "text": "", "attachments": [], "files": []}
    try:
        mail = BytesParser(policy=policy.default).parsebytes(raw)
        out["message_id"] = str(mail["Message-ID"] or "")[:2000]
        out["subject"] = str(mail["Subject"] or "")[:2000]
        froms = mail.get_all("From") or []
        people = [a.addr_spec for h in froms for a in h.addresses]
        if len(froms) == 1 and len(people) == 1 and "@" in people[0]:  # with two, which one was checked?
            out["sender"] = people[0][:400]
        if mail.is_multipart():
            out["attachments"] = [str(a.get_filename() or a.get_content_type())[:200]
                                  for a in mail.iter_attachments()][:100]
        out["files"] = _files(mail)
        part = mail.get_body(("plain", "html"))
        if part is not None:
            text = part.get_content()
            out["text"] = (html_text(text) if part.get_content_subtype() == "html" else text)[:MAX_TEXT]
    except Exception as exc:  # hostile or broken mail can fail in many ways inside the parser
        print(f"unreadable mail: {type(exc).__name__}")
    return out


def _secret(fresh: bool = False) -> str:
    global _key
    if _key is None or fresh:
        import boto3

        _key = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["KEY_ARN"])["SecretString"]
    return _key


def _fetch(object_key: str) -> bytes:
    import boto3

    return boto3.client("s3").get_object(Bucket=os.environ["BUCKET"], Key=object_key)["Body"].read()


def request_for(body: bytes, key: str, now: int, files: bool = False) -> urllib.request.Request:
    digest = hashlib.sha256(body).hexdigest()
    return urllib.request.Request(os.environ["APP_URL"] + "/v1/mail", data=body, method="POST", headers={
        "Content-Type": "application/json", "X-Mail-Time": str(now), "X-Mail-Digest": digest,
        "X-Mail-Signature": hmac.new(key.encode(), f"{now}.{digest}".encode(), hashlib.sha256).hexdigest(),
        **({"X-Mail-Files": "yes"} if files else {})})  # the app takes a bigger request then


def _post(body: bytes, files: bool) -> str:
    for fresh in (False, True):
        try:
            request = request_for(body, _secret(fresh), int(time.time()), files)
            with urllib.request.urlopen(request, timeout=75) as answer:
                return json.load(answer)["status"]
        except urllib.error.HTTPError as exc:
            if exc.code != 401 or fresh:  # the key may have been replaced since this copy started
                raise
    raise AssertionError


def posts_for(note: dict, raw: bytes) -> list[dict]:
    """One post for each address the mail was for. The checks are SES's own, never what the mail says about itself."""
    receipt, mail = note["receipt"], read_mail(raw)
    mail["message_id"] = mail["message_id"] or note["mail"]["messageId"]
    verdicts = {k: str(receipt.get(f"{k}Verdict", {}).get("status", "")) for k in ("virus", "spam", "dmarc")}
    return [{**mail, "recipient": to, "verdicts": verdicts} for to in sorted(set(receipt["recipients"]))]


def handler(event, context):
    for record in event["Records"]:  # one at a time, see mail.tf
        note = json.loads(record["body"])
        if note.get("notificationType") != "Received":  # SES sends one test note when it's set up
            print("ignored a note that isn't about mail")
            continue
        for post in posts_for(note, _fetch(note["receipt"]["action"]["objectKey"])):
            print(note["mail"]["messageId"], _post(json.dumps(post).encode(), bool(post["files"])))
