# -*- coding: utf-8 -*-
#
# Created By: Prabu Munuswamy
#
"""Email the GitHub UiPath Search report (Excel workbook + JSON) via SMTP.

Designed for Gmail with an App Password, but works with any SMTP server that
supports implicit TLS (port 465) or STARTTLS (port 587). Standard library
only.

Configuration (environment variables):

    MAIL_USERNAME   SMTP login and sender address, e.g. you@gmail.com
    MAIL_PASSWORD   SMTP password; for Gmail a 16-character App Password
    MAIL_TO         Comma-separated recipients (default: MAIL_USERNAME)
    SMTP_HOST       Default smtp.gmail.com
    SMTP_PORT       Default 465 (implicit TLS); 587 uses STARTTLS
    REPORT_DIR      Folder holding results_*.xlsx / results_*.json and an
                    optional summary.md (default: results)
    REPORT_SUBJECT  Optional subject line override
    RUN_URL         Optional link to the workflow run, added to the body

When MAIL_USERNAME or MAIL_PASSWORD is missing the script logs a notice and
exits 0, so an unconfigured repository never fails its search run. Passwords
are never logged.
"""

import glob
import logging
import mimetypes
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage

logger = logging.getLogger("send_report")

DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 465
DEFAULT_REPORT_DIR = "results"
# Gmail rejects messages over 25 MB; stay safely below it.
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
SMTP_TIMEOUT = 60

_XLSX_TYPE = ("application",
              "vnd.openxmlformats-officedocument.spreadsheetml.sheet")


class MailConfigError(Exception):
    """Raised when the mail configuration is invalid."""


def parse_recipients(raw, fallback):
    """Split a comma/semicolon separated list; fall back when empty."""
    parts = [p.strip() for p in (raw or "").replace(";", ",").split(",")]
    recipients = [p for p in parts if p]
    if not recipients and fallback:
        recipients = [fallback]
    for addr in recipients:
        if "@" not in addr or " " in addr:
            raise MailConfigError("Invalid recipient address: %r" % addr)
    return recipients


def find_report_files(report_dir):
    """Return the newest results_*.xlsx and results_*.json (either may be
    None), plus the summary.md path if present."""
    def newest(pattern):
        matches = glob.glob(os.path.join(report_dir, pattern))
        return max(matches, key=os.path.getmtime) if matches else None

    summary = os.path.join(report_dir, "summary.md")
    return (newest("results_*.xlsx"), newest("results_*.json"),
            summary if os.path.isfile(summary) else None)


def build_message(sender, recipients, subject, body, attachments):
    """Build the EmailMessage with the given attachment paths.

    Attachments above MAX_ATTACHMENT_BYTES are skipped and noted in the body
    so the email still goes out.
    """
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject

    skipped = []
    files = []
    for path in attachments:
        if not path:
            continue
        size = os.path.getsize(path)
        if size > MAX_ATTACHMENT_BYTES:
            skipped.append("%s (%.1f MB)" % (os.path.basename(path),
                                              size / 1048576.0))
            continue
        files.append(path)

    if skipped:
        body += ("\n\nNot attached (too large for email; download them from "
                 "the workflow run instead): " + ", ".join(skipped))
    msg.set_content(body)

    for path in files:
        name = os.path.basename(path)
        if name.lower().endswith(".xlsx"):
            maintype, subtype = _XLSX_TYPE
        else:
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
        with open(path, "rb") as fh:
            msg.add_attachment(fh.read(), maintype=maintype, subtype=subtype,
                               filename=name)
    return msg


def build_body(summary_path, run_url, has_workbook):
    """Plain-text body: the run summary (Markdown) plus the run link."""
    lines = []
    if summary_path:
        with open(summary_path, encoding="utf-8") as fh:
            lines.append(fh.read().strip())
    else:
        lines.append("GitHub UiPath Search finished.")
    if not has_workbook:
        lines.append("")
        lines.append("No matches were found, so there is no workbook "
                     "attached.")
    if run_url:
        lines.append("")
        lines.append("Workflow run: %s" % run_url)
    return "\n".join(lines) + "\n"


def send(msg, host, port, username, password):
    """Send msg over implicit TLS (465) or STARTTLS (any other port)."""
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context,
                              timeout=SMTP_TIMEOUT) as server:
            server.login(username, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT) as server:
            server.starttls(context=context)
            server.login(username, password)
            server.send_message(msg)


def main(env=None):
    """Entry point. Returns a process exit code."""
    if env is None:
        env = os.environ
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: "
                               "%(message)s")

    username = env.get("MAIL_USERNAME", "").strip()
    password = env.get("MAIL_PASSWORD", "").replace(" ", "").strip()
    if not username or not password:
        logger.info("MAIL_USERNAME / MAIL_PASSWORD not set; skipping email")
        return 0

    try:
        recipients = parse_recipients(env.get("MAIL_TO", ""), username)
        port = int(env.get("SMTP_PORT", "").strip() or DEFAULT_SMTP_PORT)
    except (MailConfigError, ValueError) as exc:
        logger.error("Mail configuration error: %s", exc)
        return 2
    host = env.get("SMTP_HOST", "").strip() or DEFAULT_SMTP_HOST
    report_dir = env.get("REPORT_DIR", "").strip() or DEFAULT_REPORT_DIR

    xlsx, json_report, summary = find_report_files(report_dir)
    subject = (env.get("REPORT_SUBJECT", "").strip()
               or "GitHub UiPath Search report")
    body = build_body(summary, env.get("RUN_URL", "").strip(), bool(xlsx))
    msg = build_message(username, recipients, subject, body,
                        [xlsx, json_report])

    try:
        send(msg, host, port, username, password)
    except smtplib.SMTPAuthenticationError:
        logger.error("SMTP login failed for %s. For Gmail, use a 16-character "
                     "App Password (2-Step Verification must be on), not "
                     "your normal password.", username)
        return 1
    except (smtplib.SMTPException, OSError) as exc:
        logger.error("Sending the report failed: %s", exc)
        return 1

    logger.info("Report emailed to %d recipient(s)%s", len(recipients),
                "" if xlsx else " (no workbook: no matches)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
