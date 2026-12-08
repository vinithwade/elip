"""Unit tests for the production platform modules.

These do not need a database. They cover the security- and correctness-critical helpers:
signed storage URLs, OAuth PKCE, webhook signatures, token scoping, CSRF, notification
rendering, configuration fail-closed behaviour, and the offline eval gate.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import urllib.parse
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from starlette.requests import Request

from vela import ats, billing, main, oauth, observability, privacy, queue, rate_limit, storage
from vela.api import admin as admin_api
from vela.config import Settings, settings
from vela.errors import ApiError
from vela.evals.runner import run_suites
from vela.notifications import render
from vela.security import create_token, decode_token
from vela.session import csrf_token, safe_next, verify_csrf


def make_request(headers: dict[str, str] | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "GET", "path": "/x", "headers": raw, "client": ("1.2.3.4", 1234)})


# --------------------------------------------------------------------------- queue


class TestQueue:
    def test_backoff_is_capped(self):
        assert queue.backoff_seconds(0) == 5
        assert queue.backoff_seconds(1) == 10
        assert queue.backoff_seconds(2) == 20
        assert queue.backoff_seconds(100) == 900

    def test_next_run_is_in_the_future(self):
        before = datetime.now(UTC)
        later = queue.next_run(30)
        assert later >= before + timedelta(seconds=25)


# ---------------------------------------------------------------------- rate limit


class TestRateLimit:
    def test_bucket_start_aligns_window(self):
        assert rate_limit.bucket_start(125.9, 60) == 120
        assert rate_limit.bucket_start(59.9, 60) == 0

    def test_hashed_key_never_contains_identity(self):
        key = rate_limit.hashed_key("api", "ip:203.0.113.7")
        assert "203.0.113.7" not in key
        assert len(key) == 64
        assert key == rate_limit.hashed_key("api", "ip:203.0.113.7")

    def test_limit_for_path_selects_scope(self):
        assert rate_limit.limit_for_path("/v1/auth/otp/request").scope == "auth"
        assert rate_limit.limit_for_path("/mcp").scope == "mcp"
        assert rate_limit.limit_for_path("/v1/jobs").scope == "api"
        assert rate_limit.limit_for_path("/v1/auth/otp/request").window_seconds == 3600

    def test_identity_prefers_bearer_token_then_session_then_ip(self):
        bearer = make_request({"authorization": "Bearer abc.def.ghi"})
        assert rate_limit.identity(bearer).startswith("token:")
        session = make_request({"cookie": f"{settings.session_cookie_name}=sess123"})
        assert rate_limit.identity(session).startswith("session:")
        assert rate_limit.identity(make_request()) == "ip:1.2.3.4"

    def test_forwarded_for_is_ignored_unless_trusted(self):
        request = make_request({"x-forwarded-for": "9.9.9.9"})
        assert rate_limit.client_ip(request) == "1.2.3.4"


# ------------------------------------------------------------------------- storage


class TestStorage:
    def test_safe_key_rejects_traversal(self):
        with pytest.raises(ValueError):
            storage.safe_key("../etc/passwd")
        with pytest.raises(ValueError):
            storage.safe_key("a/../../b")
        with pytest.raises(ValueError):
            storage.safe_key("dir/")
        assert storage.safe_key("/resume/abc.pdf") == "resume/abc.pdf"

    async def test_local_round_trip_and_signed_url(self, tmp_path):
        store = storage.LocalStorage(tmp_path)
        key = await store.put("resume/cv.txt", b"hello", "text/plain")
        obj = await store.get(key)
        assert obj.data == b"hello"
        assert obj.content_type == "text/plain"

        url = await store.signed_url(key, filename="cv.txt")
        assert "/v1/files/" in url
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        expires = int(query["e"][0])
        signature = query["s"][0]
        assert storage.verify_signature(key, expires, signature)
        assert not storage.verify_signature(key, expires, signature + "0")
        assert not storage.verify_signature(key, int(time.time()) - 1, signature)

        await store.delete(key)
        with pytest.raises(FileNotFoundError):
            await store.get(key)

    async def test_health_reports_ok(self, tmp_path):
        assert await storage.LocalStorage(tmp_path).health() == "ok"


# --------------------------------------------------------------------------- oauth


class TestOAuth:
    def test_pkce_s256_round_trip(self):
        verifier = "a" * 64
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        assert oauth.verify_pkce(verifier, challenge)
        assert not oauth.verify_pkce(verifier + "x", challenge)
        assert not oauth.verify_pkce("", challenge)

    def test_scopes_default_and_validation(self):
        assert oauth.parse_scopes(None) == oauth.DEFAULT_SCOPES
        assert oauth.parse_scopes("jobs:read profile:read") == ["jobs:read", "profile:read"]
        with pytest.raises(oauth.OAuthError):
            oauth.parse_scopes("admin:everything")

    def test_redirect_uri_validation(self):
        assert oauth.validate_redirect("https://app.example/cb") == "https://app.example/cb"
        assert oauth.validate_redirect("http://localhost:33418/cb")
        for bad in ("http://evil.example/cb", "/relative", "https://app.example/cb#frag"):
            with pytest.raises(oauth.OAuthError):
                oauth.validate_redirect(bad)

    def test_redirect_with_preserves_existing_query(self):
        assert oauth.redirect_with("https://x/cb?foo=1", {"code": "c"}) == (
            "https://x/cb?foo=1&code=c"
        )
        assert oauth.redirect_with("https://x/cb", {"code": "c"}) == "https://x/cb?code=c"


# ------------------------------------------------------------------------- billing


class TestBilling:
    def test_fake_signature(self):
        invoice_id = str(uuid.uuid4())
        signature = billing._fake_signature(invoice_id)
        assert billing.verify_fake_signature(invoice_id, signature)
        assert not billing.verify_fake_signature(str(uuid.uuid4()), signature)
        assert not billing.verify_fake_signature(invoice_id, "nope")

    def test_stripe_signature_tolerance(self):
        secret = "whsec_test"
        body = b'{"type":"checkout.session.completed"}'
        timestamp = int(time.time())
        signed = f"{timestamp}.".encode() + body
        digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        header = f"t={timestamp},v1={digest}"
        assert billing.stripe_signature(body, header, secret)
        assert not billing.stripe_signature(body, header, "wrong")
        assert not billing.stripe_signature(body + b"x", header, secret)
        old = f"t={timestamp - 3600},v1={digest}"
        assert not billing.stripe_signature(body, old, secret)

    def test_event_parsing(self):
        body = b'{"type":"checkout.session.completed","data":{"object":{"id":"cs_1"}}}'
        event = billing.stripe_event_from_body(body)
        assert event["type"] == "checkout.session.completed"
        assert billing.form_encode({"a": "b c"}) == "a=b+c"


# ------------------------------------------------------------------------- privacy


class TestPrivacy:
    def test_anonymized_email_is_not_the_original(self):
        cid = uuid.uuid4()
        email = privacy.anonymized_email(cid)
        assert email.startswith("deleted+")
        assert email.endswith("@invalid.vela")
        assert str(cid)[:12] in email

    def test_jsonable_handles_nested_values(self):
        cid = uuid.uuid4()
        value = privacy._jsonable({"id": cid, "when": datetime(2026, 1, 2, tzinfo=UTC), "xs": [cid]})
        assert value["id"] == str(cid)
        assert value["when"].startswith("2026-01-02")
        assert value["xs"] == [str(cid)]


# ------------------------------------------------------------------------ security


class TestSecurityAndSession:
    def test_token_round_trip_scopes_and_channel(self):
        cid = str(uuid.uuid4())
        token = create_token(cid, "candidate", scopes=["jobs:read"], channel="mcp", ttl_seconds=60)
        claims = decode_token(token)
        assert claims["sub"] == uuid.UUID(cid)
        assert claims["typ"] == "candidate"
        assert claims["ch"] == "mcp"
        assert claims["scopes"] == ["jobs:read"]
        assert claims["jti"]
        assert claims["iss"] == settings.public_base_url.rstrip("/")

    def test_expired_token_is_rejected(self):
        token = create_token(str(uuid.uuid4()), "candidate", ttl_seconds=-1)
        with pytest.raises(ApiError):
            decode_token(token)

    def test_malformed_subject_is_rejected(self):
        token = create_token("not-a-uuid", "candidate", ttl_seconds=60)
        with pytest.raises(ApiError):
            decode_token(token)

    def test_admin_subject_is_an_email_not_a_uuid(self):
        token = create_token("ops@vela.test", "admin", ttl_seconds=60)
        claims = decode_token(token)
        assert claims["sub"] == "ops@vela.test"
        assert claims["typ"] == "admin"

    def test_safe_next_blocks_offsite_redirects(self):
        assert safe_next("/app/jobs/1") == "/app/jobs/1"
        for bad in ("https://evil.example", "//evil.example", "javascript:alert(1)", "app"):
            assert safe_next(bad) == "/app"

    def test_csrf_is_bound_to_session_jti(self):
        actor = {"sub": uuid.uuid4(), "jti": "jti-1", "typ": "candidate"}
        token = csrf_token(actor)
        verify_csrf(actor, token)
        other = {**actor, "jti": "jti-2"}
        with pytest.raises(ApiError):
            verify_csrf(other, token)
        with pytest.raises(ApiError):
            verify_csrf(actor, "")


# --------------------------------------------------------------------- notifications


class TestNotifications:
    def test_otp_renders_code(self):
        to, subject, text, html = render("otp", {"email": "a@b.test", "code": "123456"})
        assert to == "a@b.test"
        assert "123456" in subject and "123456" in text
        assert "<div" in html

    def test_intro_request_never_includes_contact(self):
        _, _, text, _ = render(
            "intro_requested",
            {"candidate_email": "secret@c.test", "candidate_name": "Asha", "company": "Acme"},
        )
        assert "secret@c.test" not in text
        assert "/app/introductions" in text

    def test_unknown_topic_fails_loudly(self):
        with pytest.raises(ValueError):
            render("nope", {})


# -------------------------------------------------------------------------- config


class TestConfig:
    def test_production_rejects_dev_secrets(self):
        bad = Settings(
            _env_file=None,
            env="prod",
            strict_production=True,
            jwt_secret="dev-only-change-me",
            otp_pepper="dev-only-pepper",
            public_base_url="http://localhost:8000",
            email_backend="log",
        )
        with pytest.raises(RuntimeError) as exc:
            bad.validate()
        message = str(exc.value)
        assert "JWT_SECRET" in message
        assert "OTP_PEPPER" in message
        assert "EMAIL_BACKEND" in message
        assert "https" in message

    def test_production_accepts_complete_config(self):
        good = Settings(
            _env_file=None,
            env="prod",
            strict_production=True,
            jwt_secret="x" * 48,
            otp_pepper="y" * 48,
            public_base_url="https://tryvela.ai",
            app_base_url="https://tryvela.ai",
            email_backend="postmark",
            postmark_token="pm",
            storage_backend="local",
            billing_provider="stripe",
            stripe_secret_key="sk_live_test",
            stripe_webhook_secret="whsec_test",
            allowed_hosts="tryvela.ai",
            admin_emails="ops@tryvela.ai",
            metrics_token="metrics-secret",
        )
        good.validate()

    def test_production_accepts_manual_billing(self):
        good = Settings(
            _env_file=None,
            env="prod",
            strict_production=True,
            jwt_secret="x" * 48,
            otp_pepper="y" * 48,
            public_base_url="https://vela.example",
            app_base_url="https://vela.example",
            email_backend="smtp",
            smtp_host="smtp.gmail.com",
            smtp_port=587,
            smtp_user="ops@vela.example",
            smtp_password="app-password",
            smtp_starttls=True,
            storage_backend="local",
            billing_provider="manual",
            allowed_hosts="vela.example",
            admin_emails="ops@vela.example",
            metrics_token="metrics-secret",
        )
        good.validate()

    def test_production_requires_metrics_token(self):
        bad = Settings(
            _env_file=None,
            env="prod",
            strict_production=True,
            jwt_secret="x" * 48,
            otp_pepper="y" * 48,
            public_base_url="https://tryvela.ai",
            app_base_url="https://tryvela.ai",
            email_backend="postmark",
            postmark_token="pm",
            storage_backend="local",
            billing_provider="stripe",
            stripe_secret_key="sk_live_test",
            stripe_webhook_secret="whsec_test",
            allowed_hosts="tryvela.ai",
            admin_emails="ops@tryvela.ai",
        )
        with pytest.raises(RuntimeError) as exc:
            bad.validate()
        assert "METRICS_TOKEN" in str(exc.value)

    def test_unknown_providers_are_rejected_in_dev_too(self):
        bad = Settings(_env_file=None, env="dev", storage_backend="ftp")
        with pytest.raises(RuntimeError):
            bad.validate()

    def test_production_rejects_fake_billing_and_open_hosts(self):
        bad = Settings(
            _env_file=None,
            env="prod",
            strict_production=True,
            jwt_secret="x" * 48,
            otp_pepper="y" * 48,
            public_base_url="https://tryvela.ai",
            app_base_url="https://tryvela.ai",
            email_backend="postmark",
            postmark_token="pm",
            storage_backend="local",
            admin_emails="ops@tryvela.ai",
            allowed_hosts="*",
        )
        with pytest.raises(RuntimeError) as exc:
            bad.validate()
        message = str(exc.value)
        assert "BILLING_PROVIDER" in message
        assert "ALLOWED_HOSTS" in message


# --------------------------------------------------------------------------- evals


class TestEvalGate:
    def test_offline_suites_pass(self):
        report = run_suites()
        assert report["passed"], [s for s in report["suites"] if not s["ok"]]
        names = {s["suite"] for s in report["suites"]}
        assert names == {
            "reason.citations",
            "filters.hard_only_confirmed",
            "tailor.no_fabrication",
            "outcomes.recruiter_labels",
        }
        for suite in report["suites"]:
            assert suite["total"] > 0
            assert suite["pass_rate"] == 1.0


# ---------------------------------------------------------------------- outbound SSRF


class _FakeStream:
    def __init__(self, addr):
        self.addr = addr
        self.closed = False

    async def read(self, max_bytes, timeout=None):
        return b""

    async def write(self, buffer, timeout=None):
        return None

    async def aclose(self):
        self.closed = True

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self

    def get_extra_info(self, info):
        if info == "server_addr":
            return self.addr
        return None


class _FakeBackend:
    def __init__(self, addr):
        self.addr = addr
        self.stream = _FakeStream(addr)

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        return self.stream

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("unexpected unix socket")

    async def sleep(self, seconds):
        return None


class TestOutboundSSRF:
    def test_ip_classification(self):
        assert ats._is_public_ip("8.8.8.8")
        assert ats._is_public_ip("2606:4700:4700::1111")
        for private in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1"):
            assert not ats._is_public_ip(private)

    async def test_backend_rejects_private_peer_and_closes(self):
        fake = _FakeBackend(("127.0.0.1", 443))
        backend = ats.PublicOnlyBackend(inner=fake, allow_private=False)
        with pytest.raises(ats.DeliveryError):
            await backend.connect_tcp("rebind.example", 443)
        assert fake.stream.closed

    async def test_backend_allows_public_peer(self):
        fake = _FakeBackend(("93.184.216.34", 443))
        backend = ats.PublicOnlyBackend(inner=fake, allow_private=False)
        stream = await backend.connect_tcp("example.com", 443)
        assert not fake.stream.closed
        assert stream.get_extra_info("server_addr") == ("93.184.216.34", 443)

    async def test_allow_private_escape_hatch(self):
        fake = _FakeBackend(("127.0.0.1", 80))
        backend = ats.PublicOnlyBackend(inner=fake, allow_private=True)
        stream = await backend.connect_tcp("localhost", 80)
        assert not fake.stream.closed
        assert stream.get_extra_info("server_addr") is not None

    async def test_outbound_client_installs_the_peer_checking_backend(self, monkeypatch):
        monkeypatch.setattr(settings, "webhook_allow_private", False)
        client = ats.outbound_client()
        try:
            backend = client._transport._pool._network_backend  # type: ignore[attr-defined]
            assert isinstance(backend, ats.PublicOnlyBackend)
        finally:
            await client.aclose()


# ---------------------------------------------------------------- HTTP hardening


class TestHTTPHardening:
    async def test_security_headers_and_csp(self):
        from starlette.responses import Response as StarletteResponse

        request = make_request()
        response = await main.security_headers(
            request, lambda _: _async_value(StarletteResponse("ok"))
        )
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert "default-src 'self'" in response.headers["content-security-policy"]

    async def test_declared_oversize_body_is_rejected_before_routing(self):
        request = make_request({"content-length": "999999999"})
        response = await main.security_headers(request, lambda _: _async_value(None))
        assert response.status_code == 413


async def _async_value(value):
    return value


class TestMetricsAuth:
    async def test_missing_or_wrong_token_is_forbidden(self, monkeypatch):
        monkeypatch.setattr(settings, "metrics_token", "scrape-secret")
        request = make_request({"authorization": "Bearer wrong"})
        response = await observability.metrics_endpoint(request)
        assert response.status_code == 403


class TestStripeRefunds:
    async def test_charge_refunded_marks_invoice(self, monkeypatch):
        calls = []

        async def fake_fetchrow(query, *args):
            calls.append((query, args))
            return {"id": uuid.uuid4()}

        async def fake_execute(*args, **kwargs):
            return "INSERT 0 1"

        monkeypatch.setattr(billing.db, "fetchrow", fake_fetchrow)
        monkeypatch.setattr(billing.db, "execute", fake_execute)
        result = await billing.handle_stripe_event(
            {
                "type": "charge.refunded",
                "data": {"object": {"payment_intent": "pi_123"}},
            }
        )
        assert result == "refunded"
        assert calls and calls[0][1] == ("pi_123",)

    async def test_pending_refund_update_is_ignored(self, monkeypatch):
        async def fake_fetchrow(*args, **kwargs):
            raise AssertionError("should not touch the database")

        monkeypatch.setattr(billing.db, "fetchrow", fake_fetchrow)
        result = await billing.handle_stripe_event(
            {
                "type": "refund.updated",
                "data": {"object": {"status": "pending", "payment_intent": "pi_x"}},
            }
        )
        assert result == "ignored_refund"


class TestAdminAudit:
    async def test_operator_email_is_the_audit_actor(self, monkeypatch):
        captured = {}

        async def fake_execute(query, *args):
            captured["query"] = query
            captured["args"] = args

        monkeypatch.setattr(admin_api.db, "execute", fake_execute)
        await admin_api._audit(
            {"sub": "ops@vela.local"}, "source_created", "job_source", "not-a-uuid", {"name": "x"}
        )
        assert captured["args"][0] == "ops@vela.local"
        assert captured["args"][3] is None  # non-UUID object ids are kept in `after`
        assert captured["args"][4]["id_ref"] == "not-a-uuid"


class TestAdminOps:
    def test_source_validation(self):
        with pytest.raises(ApiError):
            admin_api._clean_source(
                admin_api.SourceIn(kind="scraper", name="x")
            )
        with pytest.raises(ApiError):
            admin_api._clean_source(
                admin_api.SourceIn(kind="ats", name="x", interval_hours=-1)
            )
        cleaned = admin_api._clean_source(
            admin_api.SourcePatch(kind="ats", name="  Acme  ", interval_hours=12)
        )
        assert cleaned["name"] == "Acme"
        assert cleaned["interval_hours"] == 12

    async def test_requeue_resets_attempts_and_is_audited(self, monkeypatch):
        captured = {}
        now = datetime.now(UTC)

        async def fake_fetchrow(query, *args):
            captured["row_args"] = args
            return {"id": 7, "kind": "digest.run", "attempts": 0, "run_at": now}

        async def fake_execute(query, *args):
            captured["audit"] = args

        monkeypatch.setattr(admin_api.db, "fetchrow", fake_fetchrow)
        monkeypatch.setattr(admin_api.db, "execute", fake_execute)
        result = await admin_api.requeue_job(7, {"sub": "ops@vela.local"})
        assert result["status"] == "queued"
        assert captured["row_args"] == (7,)
        assert captured["audit"][0] == "ops@vela.local"
        assert captured["audit"][1] == "queue_requeued"
        assert captured["audit"][4]["id_ref"] == "7"


class TestProfileReviewGate:
    async def test_digest_refuses_unconfirmed_profile(self, monkeypatch):
        from vela.matching import digest

        async def fake_fetchrow(query, *args):
            if "from candidate" in query:
                return {
                    "id": uuid.uuid4(),
                    "email": "a@example.com",
                    "name": "A",
                    "searching": True,
                    "digest_enabled": True,
                    "timezone": "UTC",
                }
            return {"version": 1, "facts": {}, "summary": "", "embedding": None, "confirmed_at": None}

        monkeypatch.setattr(digest.db, "fetchrow", fake_fetchrow)
        result = await digest.run_for_candidate(str(uuid.uuid4()))
        assert result["status"] == "profile_unconfirmed"
