import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from cryptography.hazmat.primitives import serialization
from cryptography.fernet import Fernet
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import BackgroundTasks, HTTPException, Response
from starlette.requests import Request

import admin_api


class AdminApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "private" / "requests.sqlite3"
        self.env = patch.dict(os.environ, {
            "HSBG_ADMIN_DB_PATH": str(self.db),
            "HSBG_REQUEST_IP_PEPPER": "test-only-pepper-0123456789abcdef0123456789abcdef",
            "HSBG_API_KEY_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        }, clear=False)
        self.env.start()
        admin_api.initialize_database()
        self.now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
        self.payload = admin_api.AccessRequestPayload(
            project="Companion app", email="dev@example.org",
            url="https://example.org", purpose="Show public Battlegrounds rankings.",
            credit=True,
        )

    def tearDown(self):
        self.env.stop()
        admin_api._db_ready_paths.discard(str(self.db))
        self.temp.cleanup()

    def test_daily_ip_limit_is_five_and_ip_is_not_stored(self):
        for _ in range(5):
            admin_api.create_access_request(self.payload, "203.0.113.8", self.now)
        with self.assertRaises(HTTPException) as caught:
            admin_api.create_access_request(self.payload, "203.0.113.8", self.now)
        self.assertEqual(caught.exception.status_code, 429)
        with sqlite3.connect(self.db) as connection:
            stored = connection.execute("SELECT ip_digest FROM api_access_requests").fetchall()
            self.assertEqual(len(stored), 5)
            self.assertNotIn("203.0.113.8", repr(stored))
            self.assertTrue(all(len(row[0]) == 64 for row in stored))

    def test_limit_is_per_ip_and_utc_day(self):
        for _ in range(5):
            admin_api.create_access_request(self.payload, "203.0.113.8", self.now)
        admin_api.create_access_request(self.payload, "203.0.113.9", self.now)
        tomorrow = self.now.replace(day=16)
        admin_api.create_access_request(self.payload, "203.0.113.8", tomorrow)

    def test_new_request_schedules_private_notification_to_personal_address(self):
        request = Request({"type": "http", "method": "POST", "path": "/api/access-requests",
                           "headers": [(b"x-real-ip", b"203.0.113.50")], "query_string": b"",
                           "server": ("test", 443), "client": ("127.0.0.1", 1), "scheme": "https"})
        background = BackgroundTasks()
        with patch.dict(os.environ, {
            "HSBG_ADMIN_EMAIL": "access-owner@example.org",
            "HSBG_ADMIN_NOTIFICATION_EMAIL": "personal@example.org",
        }, clear=False):
            result = admin_api.submit_access_request(self.payload, request, background)
            self.assertEqual(result["status"], "pending")
            self.assertEqual(len(background.tasks), 1)
            with patch.object(admin_api, "_send_email", return_value="email_notice_123") as sender:
                task = background.tasks[0]
                task.func(*task.args, **task.kwargs)
        recipient, subject, text_body, html_body, idempotency_key = sender.call_args.args
        self.assertEqual(recipient, "personal@example.org")
        self.assertEqual(subject, "New HSBG API access request")
        self.assertIn(self.payload.project, text_body)
        self.assertIn(self.payload.email, text_body)
        self.assertIn("admin.hsbg.win/admin", text_body)
        self.assertEqual(idempotency_key, "hsbg-request-" + result["id"])
        self.assertIn("personal@example.org", recipient)
        self.assertNotIn("<script>", html_body)

    def test_request_notification_failure_does_not_undo_submission_or_log_request_data(self):
        with patch.dict(os.environ, {"HSBG_ADMIN_EMAIL": "owner@example.org"}, clear=False):
            with patch.object(admin_api, "_send_email", side_effect=HTTPException(502, "simulated")):
                with self.assertLogs("hsbg.admin", level="WARNING") as captured:
                    admin_api._notify_admin_of_access_request(self.payload, "request-id-test")
        self.assertTrue(any("request-id-test" in line for line in captured.output))
        self.assertFalse(any(self.payload.email in line or self.payload.purpose in line for line in captured.output))

    def test_credit_and_request_length_are_required(self):
        with self.assertRaises(Exception):
            admin_api.AccessRequestPayload(
                project="App", email="dev@example.org", purpose="Too short", credit=False
            )

    def test_admin_fails_closed_without_access_configuration_or_token(self):
        request = Request({"type": "http", "method": "GET", "path": "/admin/api/requests",
                           "headers": [], "query_string": b"", "server": ("test", 443),
                           "client": ("127.0.0.1", 1), "scheme": "https"})
        for key in ("HSBG_ACCESS_TEAM_DOMAIN", "HSBG_ADMIN_ACCESS_AUD", "HSBG_ADMIN_EMAIL"):
            os.environ.pop(key, None)
        with self.assertRaises(HTTPException) as caught:
            admin_api.require_access_admin(request)
        self.assertEqual(caught.exception.status_code, 503)
        os.environ.update({
            "HSBG_ACCESS_TEAM_DOMAIN": "test-team.cloudflareaccess.com",
            "HSBG_ADMIN_ACCESS_AUD": "test-audience",
            "HSBG_ADMIN_EMAIL": "owner@example.org",
        })
        with self.assertRaises(HTTPException) as caught:
            admin_api.require_access_admin(request)
        self.assertEqual(caught.exception.status_code, 401)

    def test_admin_requires_valid_signed_cloudflare_token_and_matching_email(self):
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private_pem = private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        public_pem = private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        os.environ.update({
            "HSBG_ACCESS_TEAM_DOMAIN": "test-team.cloudflareaccess.com",
            "HSBG_ADMIN_ACCESS_AUD": "test-audience",
            "HSBG_ADMIN_EMAIL": "owner@example.org",
        })
        issued = datetime.now(timezone.utc)
        claims = {
            "iss": "https://test-team.cloudflareaccess.com",
            "aud": "test-audience", "sub": "owner", "email": "owner@example.org",
            "iat": int(issued.timestamp()), "exp": int(issued.timestamp()) + 600,
        }
        token = jwt.encode(claims, private_pem, algorithm="RS256")
        request = Request({"type": "http", "method": "GET", "path": "/admin/api/requests",
                           "headers": [(b"cf-access-jwt-assertion", token.encode())],
                           "query_string": b"", "server": ("test", 443),
                           "client": ("127.0.0.1", 1), "scheme": "https"})
        client = SimpleNamespace(get_signing_key_from_jwt=lambda _: SimpleNamespace(key=public_pem))
        with patch.object(admin_api, "_jwks_client", return_value=client):
            self.assertEqual(admin_api.require_access_admin(request)["email"], "owner@example.org")
            other_claims = {**claims, "email": "intruder@example.org"}
            other_token = jwt.encode(other_claims, private_pem, algorithm="RS256")
            denied = Request({**request.scope, "headers": [(b"cf-access-jwt-assertion", other_token.encode())]})
            with self.assertRaises(HTTPException) as caught:
                admin_api.require_access_admin(denied)
            self.assertEqual(caught.exception.status_code, 403)

    def test_same_origin_json_guard(self):
        os.environ["HSBG_ADMIN_ORIGIN"] = "https://admin.example.org/"
        request = Request({"type": "http", "method": "POST", "path": "/admin/api/x",
                           "headers": [(b"origin", b"https://admin.example.org"),
                                       (b"content-type", b"application/json"),
                                       (b"sec-fetch-site", b"same-origin")],
                           "query_string": b"", "server": ("test", 443),
                           "client": ("127.0.0.1", 1), "scheme": "https"})
        admin_api.require_same_origin_json(request)
        bad = Request({**request.scope, "headers": [(b"origin", b"https://evil.example.org"),
                                                      (b"content-type", b"application/json")]})
        with self.assertRaises(HTTPException) as caught:
            admin_api.require_same_origin_json(bad)
        self.assertEqual(caught.exception.status_code, 403)

    def test_approval_failure_keeps_request_pending_and_retry_uses_same_email_and_activates_hash_only_key(self):

        request_id = admin_api.create_access_request(self.payload, "203.0.113.40", self.now)["id"]
        with patch.object(admin_api, "_send_email", side_effect=HTTPException(status_code=502, detail="simulated")) as sender:
            with self.assertRaises(HTTPException):
                admin_api.decide_request(request_id, "approve")
            with sqlite3.connect(self.db) as connection:
                state = connection.execute("SELECT status,decision FROM api_access_requests WHERE id=?", (request_id,)).fetchone()
                active = connection.execute("SELECT active,encrypted_key FROM api_credentials WHERE request_id=?", (request_id,)).fetchone()
            self.assertEqual(state, ("pending", "approve"))
            self.assertEqual(active[0], 0)
            pending_key = admin_api._decrypt_api_key(active[1])
            self.assertNotIn(pending_key, active[1])
            sender.side_effect = None
            sender.return_value = "email_test_123"
            result = admin_api.decide_request(request_id, "approve")
            self.assertEqual(result["status"], "approved")
            self.assertEqual(sender.call_args_list[0].args[-1], sender.call_args_list[1].args[-1])
            mailed_text = sender.call_args_list[1].args[1] + sender.call_args_list[1].args[2]
            self.assertIn(pending_key, mailed_text)
            with sqlite3.connect(self.db) as connection:
                status = connection.execute("SELECT status FROM api_access_requests WHERE id=?", (request_id,)).fetchone()
                credential = connection.execute("SELECT key_hash,active,encrypted_key FROM api_credentials WHERE request_id=?", (request_id,)).fetchone()
            self.assertEqual(status, ("approved",))
            self.assertEqual(credential[1], 1)
            self.assertEqual(credential[0], __import__("hashlib").sha256(pending_key.encode()).hexdigest())
            self.assertIsNone(credential[2])

    def test_decline_and_custom_templates_escape_html(self):
        row = {"project": "<script>alert(1)</script>"}
        subject, text_body, html_body = admin_api._email_content("decline", row, None, "Please revise <b>this</b> request.")
        self.assertIn("Update", subject)
        self.assertNotIn("<script>", html_body)
        self.assertIn("&lt;b&gt;", html_body)
        self.assertIn(f'href="{admin_api.API_GUIDE_URL}"', html_body)
        self.assertIn(admin_api.API_GUIDE_URL, text_body)
        subject, text_body, html_body = admin_api._email_content("custom", row, None, "Hello <img src=x>")
        self.assertIn("message", subject)
        self.assertNotIn("<img", html_body)
        self.assertIn(f'href="{admin_api.API_GUIDE_URL}"', html_body)
        self.assertIn(admin_api.API_GUIDE_URL, text_body)
        _, text_body, html_body = admin_api._email_content("approve", row, "test-key", None)
        self.assertIn(f'href="{admin_api.API_GUIDE_URL}"', html_body)
        self.assertIn(admin_api.API_GUIDE_URL, text_body)

    def test_admin_key_list_exposes_only_masked_key_metadata(self):
        request_id = admin_api.create_access_request(self.payload, "203.0.113.42", self.now)["id"]
        with patch.object(admin_api, "_send_email", return_value="email_test_keys") as sender:
            admin_api.decide_request(request_id, "approve")
        secret = __import__("re").search(r"hsbg_live_[A-Za-z0-9_-]{43}", sender.call_args.args[2]).group(0)
        result = admin_api.admin_api_keys(Response(), {})
        self.assertEqual(len(result["keys"]), 1)
        self.assertEqual(result["keys"][0]["key_prefix"], secret[:18])
        self.assertEqual(result["keys"][0]["active"], 1)
        self.assertNotIn(secret, repr(result))

    def test_request_archive_restore_and_permanent_delete(self):
        request_id = admin_api.create_access_request(self.payload, "203.0.113.43", self.now)["id"]
        admin_api.admin_archive_request(request_id, None)
        archived = admin_api.admin_list_requests(Response(), status="archived", limit=50, _={})
        self.assertEqual([row["id"] for row in archived["requests"]], [request_id])
        self.assertTrue(archived["requests"][0]["archived_at"])
        active = admin_api.admin_list_requests(Response(), status="all", limit=50, _={})
        self.assertEqual(active["requests"], [])
        admin_api.admin_restore_request(request_id, None)
        active = admin_api.admin_list_requests(Response(), status="pending", limit=50, _={})
        self.assertEqual([row["id"] for row in active["requests"]], [request_id])
        admin_api.admin_archive_request(request_id, None)
        admin_api.admin_delete_request(request_id, None)
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM api_access_requests WHERE id=?", (request_id,)).fetchone()[0], 0)

    def test_permanent_delete_requires_archive_and_no_active_key(self):
        request_id = admin_api.create_access_request(self.payload, "203.0.113.44", self.now)["id"]
        with self.assertRaises(HTTPException) as caught:
            admin_api.admin_delete_request(request_id, None)
        self.assertEqual(caught.exception.status_code, 409)
        with patch.object(admin_api, "_send_email", return_value="email_test_active"):
            admin_api.decide_request(request_id, "approve")
        admin_api.admin_archive_request(request_id, None)
        with self.assertRaises(HTTPException) as caught:
            admin_api.admin_delete_request(request_id, None)
        self.assertEqual(caught.exception.status_code, 409)
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM api_access_requests WHERE id=?", (request_id,)).fetchone()[0], 1)

    def test_issued_key_is_hash_only_rate_limited_and_usage_tracks_endpoint_not_query(self):

        request_id = admin_api.create_access_request(self.payload, "203.0.113.41", self.now)["id"]
        with patch.object(admin_api, "_send_email", return_value="email_test_456") as sender:
            admin_api.decide_request(request_id, "approve")
        token = __import__("re").search(r"hsbg_live_[A-Za-z0-9_-]{43}", sender.call_args.args[2]).group(0)
        scope = {"type": "http", "method": "GET", "path": "/api/v1/search",
                 "headers": [(b"authorization", f"Bearer {token}".encode())],
                 "query_string": b"btags=SecretSearchName", "server": ("test", 443),
                 "client": ("198.51.100.20", 10), "scheme": "https"}
        request = __import__("starlette.requests", fromlist=["Request"]).Request(scope)
        for _ in range(10):
            admin_api.require_api_key(request)
        with self.assertRaises(HTTPException) as caught:
            admin_api.require_api_key(request)
        self.assertEqual(caught.exception.status_code, 429)
        with sqlite3.connect(self.db) as connection:
            tracked = connection.execute("SELECT endpoint,request_count FROM api_usage").fetchone()
            raw_hash = connection.execute("SELECT key_hash FROM api_credentials WHERE request_id=?", (request_id,)).fetchone()[0]
        self.assertEqual(tracked, ("/api/v1/search", 10))
        self.assertNotIn("SecretSearchName", repr(tracked))
        self.assertEqual(raw_hash, __import__("hashlib").sha256(token.encode()).hexdigest())
        self.assertNotIn(token, raw_hash)
