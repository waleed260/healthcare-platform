"""Every API operation is either authenticated (session cookie) and, when it writes, CSRF
protected (X-CSRF-Token header), or explicitly listed here as public.

Reads the generated OpenAPI schema, so a new route that forgets its auth or CSRF parameter
fails CI. Adding to these lists is a deliberate security decision; say why in review.
"""
from app.main import app

# No session: health probes, sign-in/OAuth, one-time token links, the public clinic website
# and booking. Each public write is rate limited or token-bound in its own module.
PUBLIC_OPERATIONS = {
    "GET /health/live", "GET /health/ready", "GET /api/v1/health",
    "GET /api/v1/auth/google/callback", "GET /api/v1/auth/google/config", "GET /api/v1/auth/google/start",
    "POST /api/v1/auth/login", "POST /api/v1/auth/manual-invite/consume", "POST /api/v1/auth/manual-reset/consume",
    "GET /api/v1/public/availability", "GET /api/v1/public/booking-questions", "GET /api/v1/public/catalog",
    "POST /api/v1/public/bookings",
    "GET /api/v1/public/booking-management/{reference}",
    "POST /api/v1/public/booking-management/{reference}/cancel",
    "POST /api/v1/public/booking-management/{reference}/reschedule-request",
    "POST /api/v1/public/access-requests",
    "POST /api/v1/public/signup-requests", "GET /api/v1/public/signup-requests/{reference}",
    "GET /api/v1/public/sites/{hostname}", "GET /api/v1/public/sites/{hostname}/preview",
    "GET /api/v1/public/sites/{hostname}/media/{media_id}", "POST /api/v1/public/sites/{hostname}/leads",
    "GET /api/v1/public/sites/slug/{clinic_slug}", "GET /api/v1/public/sites/slug/{clinic_slug}/preview",
    "POST /api/v1/public/sites/slug/{clinic_slug}/leads",
    "GET /api/v1/public/sites/slug/{clinic_slug}/forms/{form_id}",
    "POST /api/v1/public/sites/slug/{clinic_slug}/forms/{form_id}/submit",
    # Unguessable share links: the public_slug is the capability. Submissions are rate
    # limited and idempotency-keyed; the logo is clinic branding shown to patients.
    "GET /api/v1/public/sites/slug/{clinic_slug}/forms/by-slug/{public_slug}",
    "POST /api/v1/public/sites/slug/{clinic_slug}/forms/by-slug/{public_slug}/submit",
    "GET /api/v1/public/sites/slug/{clinic_slug}/logo",
    "GET /api/v1/public/sites/slug/{clinic_slug}/posts", "GET /api/v1/public/sites/slug/{clinic_slug}/posts/{post_slug}",
    "GET /api/v1/public/sites/slug/{clinic_slug}/testimonials",
    "GET /api/v1/public/sites/slug/{clinic_slug}/results",
    "GET /api/v1/public/sites/slug/{clinic_slug}/results/{media_id}/image",
}

# Session-authenticated writes that cannot carry a CSRF token: this one issues it.
CSRF_EXEMPT_WRITES = {"POST /api/v1/auth/csrf"}


def _operations():
    for path, operations in app.openapi()["paths"].items():
        for method, operation in operations.items():
            params = {(p["in"], p["name"]) for p in operation.get("parameters", [])}
            yield f"{method.upper()} {path}", method, params


def test_every_non_public_operation_requires_a_session() -> None:
    unauthenticated = {key for key, _, params in _operations() if ("cookie", "healthcare_session") not in params}
    assert unauthenticated - PUBLIC_OPERATIONS == set(), "new operation without a session cookie; add auth or justify it in PUBLIC_OPERATIONS"
    assert PUBLIC_OPERATIONS - unauthenticated == set(), "stale PUBLIC_OPERATIONS entry; remove it"


def test_every_authenticated_write_requires_csrf() -> None:
    missing = {
        key for key, method, params in _operations()
        if method != "get" and ("cookie", "healthcare_session") in params and ("header", "X-CSRF-Token") not in params
    }
    assert missing - CSRF_EXEMPT_WRITES == set(), "authenticated write without X-CSRF-Token"
    assert CSRF_EXEMPT_WRITES <= {key for key, _, _ in _operations()}, "stale CSRF_EXEMPT_WRITES entry"
