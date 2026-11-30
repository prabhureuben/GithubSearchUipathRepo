# -*- coding: utf-8 -*-
"""Unit tests for send_report. Hermetic: the SMTP connection is stubbed."""

import os
import smtplib
import tempfile
import unittest

import send_report


class _FakeSMTP:
    """Records login/send calls; used for both SMTP_SSL and SMTP."""

    instances = []
    fail_login = False

    def __init__(self, host, port, **kwargs):
        self.host, self.port = host, port
        self.calls = []
        self.sent = None
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))
        if _FakeSMTP.fail_login:
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")

    def send_message(self, msg):
        self.sent = msg


class SendReportTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        orig = (smtplib.SMTP_SSL, smtplib.SMTP)
        self.addCleanup(lambda: (setattr(smtplib, "SMTP_SSL", orig[0]),
                                 setattr(smtplib, "SMTP", orig[1])))
        smtplib.SMTP_SSL = _FakeSMTP
        smtplib.SMTP = _FakeSMTP
        _FakeSMTP.instances = []
        _FakeSMTP.fail_login = False

    def _write(self, name, data=b"x"):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def _env(self, **extra):
        env = {"MAIL_USERNAME": "me@example.com",
               "MAIL_PASSWORD": "abcd efgh ijkl mnop",
               "REPORT_DIR": self.dir}
        env.update(extra)
        return env

    def test_skips_without_credentials(self):
        self.assertEqual(send_report.main({"REPORT_DIR": self.dir}), 0)
        self.assertEqual(_FakeSMTP.instances, [])

    def test_sends_workbook_json_and_summary(self):
        self._write("results_20260101_000000.xlsx", b"PK-xlsx")
        self._write("results_20260101_000000.json", b"[]")
        self._write("summary.md", "## Results\n- **Matching files:** 2".encode())
        rc = send_report.main(self._env(RUN_URL="https://example/run/1"))
        self.assertEqual(rc, 0)
        smtp = _FakeSMTP.instances[0]
        self.assertEqual((smtp.host, smtp.port), ("smtp.gmail.com", 465))
        # App-password spaces are stripped; recipient defaults to sender.
        self.assertIn(("login", "me@example.com", "abcdefghijklmnop"),
                      smtp.calls)
        msg = smtp.sent
        self.assertEqual(msg["To"], "me@example.com")
        names = sorted(p.get_filename() for p in msg.iter_attachments())
        self.assertEqual(names, ["results_20260101_000000.json",
                                 "results_20260101_000000.xlsx"])
        xlsx = [p for p in msg.iter_attachments()
                if p.get_filename().endswith(".xlsx")][0]
        self.assertEqual(
            xlsx.get_content_type(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        body = msg.get_body(("plain",)).get_content()
        self.assertIn("Matching files:** 2", body)
        self.assertIn("https://example/run/1", body)

    def test_no_workbook_still_emails_with_note(self):
        rc = send_report.main(self._env())
        self.assertEqual(rc, 0)
        msg = _FakeSMTP.instances[0].sent
        self.assertEqual(list(msg.iter_attachments()), [])
        self.assertIn("No matches were found",
                      msg.get_body(("plain",)).get_content())

    def test_multiple_recipients_and_starttls_port(self):
        self._write("results_1.xlsx")
        rc = send_report.main(self._env(MAIL_TO="a@x.com; b@y.com",
                                        SMTP_PORT="587"))
        self.assertEqual(rc, 0)
        smtp = _FakeSMTP.instances[0]
        self.assertEqual(smtp.port, 587)
        self.assertEqual(smtp.calls[0], "starttls")
        self.assertEqual(smtp.sent["To"], "a@x.com, b@y.com")

    def test_invalid_recipient_is_config_error(self):
        self.assertEqual(send_report.main(self._env(MAIL_TO="not-an-email")),
                         2)
        self.assertEqual(_FakeSMTP.instances, [])

    def test_auth_failure_returns_1(self):
        _FakeSMTP.fail_login = True
        with self.assertLogs("send_report", level="ERROR") as cm:
            rc = send_report.main(self._env())
        self.assertEqual(rc, 1)
        self.assertNotIn("abcdefghijklmnop", "\n".join(cm.output))

    def test_oversized_attachment_is_skipped_with_note(self):
        orig = send_report.MAX_ATTACHMENT_BYTES
        send_report.MAX_ATTACHMENT_BYTES = 4
        self.addCleanup(setattr, send_report, "MAX_ATTACHMENT_BYTES", orig)
        self._write("results_1.xlsx", b"0123456789")
        send_report.main(self._env())
        msg = _FakeSMTP.instances[0].sent
        self.assertEqual(list(msg.iter_attachments()), [])
        self.assertIn("Not attached", msg.get_body(("plain",)).get_content())

    def test_newest_report_is_chosen(self):
        old = self._write("results_old.xlsx")
        new = self._write("results_new.xlsx")
        os.utime(old, (1, 1))
        xlsx, _, _ = send_report.find_report_files(self.dir)
        self.assertEqual(xlsx, new)


if __name__ == "__main__":
    unittest.main()
