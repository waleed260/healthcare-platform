"""Session revocation takes effect on every API worker on the very next request.

Real HTTP against two independent uvicorn processes (separate memory, same test database): a
session is warmed on one worker, revoked through the other, and the old cookie must be refused
immediately. Before the fix, get_session served revoked sessions from a 30s per-process cache and
has_permission served stale grants from a 60s per-process cache.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pyotp
import pytest
from sqlalchemy import create_engine, text

from app.core.security import hash_password

pytestmark = pytest.mark.integration

_PASSWORD = "RevocationPass1!"
_ORIGIN = "http://localhost:3000"
_API_DIR = Path(__file__).resolve().parents[1]


def _urls() -> tuple[str, str]:
    admin = os.getenv("TEST_ADMIN_DATABASE_URL")
    runtime = os.getenv("TEST_DATABASE_URL")
    if not admin or not runtime:
        pytest.skip("PostgreSQL integration URLs are not configured")
    return admin, runtime


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_worker(database_url: str) -> tuple[subprocess.Popen, str]:
    port = _free_port()
    env = {**os.environ, "DATABASE_URL": database_url, "APP_ENV": "test", "DB_POOL_SIZE": "2", "CSRF_ALLOWED_ORIGINS": _ORIGIN}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--workers", "1", "--no-access-log"],
        cwd=_API_DIR, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base}/health/live", timeout=1).status_code == 200:
                return proc, base
        except httpx.HTTPError:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError("test API worker did not start")


def _stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


@pytest.fixture(scope="module")
def workers():
    admin_url, runtime_url = _urls()
    with create_engine(admin_url).connect() as conn:
        db_name = conn.execute(text("SELECT current_database()")).scalar_one()
    if not db_name.startswith("healthcare_test"):
        pytest.skip("refusing to run multi-process revocation tests outside a healthcare_test* database")
    a = _start_worker(runtime_url)
    b = _start_worker(runtime_url)
    try:
        yield {"A": a[1], "B": b[1], "pids": (a[0].pid, b[0].pid), "db": db_name}
    finally:
        _stop(a[0])
        _stop(b[0])


@pytest.fixture
def clinic():
    admin_url, _ = _urls()
    admin = create_engine(admin_url)
    clinic_id = uuid4()
    seed: dict = {"clinic_id": clinic_id}
    with admin.begin() as conn:
        conn.execute(text("INSERT INTO clinics (id, name, slug, status) VALUES (:id, 'Revocation Clinic', :slug, 'active')"),
                     {"id": clinic_id, "slug": f"revocation-{clinic_id}"[:80]})
        conn.execute(text("INSERT INTO patients (clinic_id, patient_number, full_name) VALUES (:c, 'P515-1', 'Synthetic Patient')"), {"c": clinic_id})
        password_hash = hash_password(_PASSWORD)
        for key, role in (("owner", "owner"), ("recep", "receptionist"), ("peer", "receptionist"), ("manager", "manager")):
            user_id = uuid4()
            email = f"{key}-{user_id}@example.test"
            conn.execute(text("""
                INSERT INTO users (id, clinic_id, normalized_email, display_name, password_hash, status)
                VALUES (:id, :cid, :email, :name, :pw, 'active')
            """), {"id": user_id, "cid": clinic_id, "email": email, "name": f"Revocation {key}", "pw": password_hash})
            role_id = conn.execute(text("SELECT id FROM roles WHERE clinic_id IS NULL AND name = :n"), {"n": role}).scalar_one()
            conn.execute(text("INSERT INTO user_roles (clinic_id, user_id, role_id) VALUES (:c, :u, :r)"), {"c": clinic_id, "u": user_id, "r": role_id})
            seed[key] = {"id": user_id, "email": email}
    try:
        yield admin, seed
    finally:
        with admin.begin() as conn:
            # 'replica' because last-owner and append-only audit triggers block teardown; it also
            # skips ON DELETE CASCADE, so every child table is deleted explicitly.
            user_ids = conn.execute(text("SELECT id FROM users WHERE clinic_id = :c"), {"c": clinic_id}).scalars().all()
            conn.execute(text("SET LOCAL session_replication_role = 'replica'"))
            users = "(SELECT id FROM users WHERE clinic_id = :c)"
            conn.execute(text("DELETE FROM audit_events WHERE clinic_id = :c"), {"c": clinic_id})
            conn.execute(text(f"DELETE FROM sessions WHERE user_id IN {users}"), {"c": clinic_id})
            conn.execute(text(f"DELETE FROM password_reset_tokens WHERE user_id IN {users}"), {"c": clinic_id})
            conn.execute(text("DELETE FROM user_roles WHERE clinic_id = :c"), {"c": clinic_id})
            conn.execute(text("DELETE FROM patients WHERE clinic_id = :c"), {"c": clinic_id})
            conn.execute(text("DELETE FROM users WHERE clinic_id = :c"), {"c": clinic_id})
            conn.execute(text("DELETE FROM clinics WHERE id = :c"), {"c": clinic_id})
        with admin.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM sessions WHERE user_id = ANY(:ids)"), {"ids": user_ids}).scalar_one() == 0


def _login(base: str, email: str, password: str = _PASSWORD) -> httpx.Client:
    client = httpx.Client(base_url=base, headers={"Origin": _ORIGIN}, timeout=10)
    response = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.status_code
    client.headers["X-CSRF-Token"] = client.cookies["csrf_token"]
    if response.json()["data"]["mfa_enrollment_required"]:
        # Owners must enroll MFA before the session unlocks anything.
        secret = client.post("/api/v1/auth/mfa/enroll").json()["secret"]
        verified = client.post("/api/v1/auth/mfa/verify", json={"code": pyotp.TOTP(secret).now()})
        assert verified.status_code == 200, verified.status_code
        client.headers["X-CSRF-Token"] = client.cookies["csrf_token"]
    return client


def _on(client: httpx.Client, base: str) -> httpx.Client:
    """The same cookie jar, sent to a different worker."""
    other = httpx.Client(base_url=base, headers=dict(client.headers), timeout=10)
    other.cookies.update(client.cookies)
    return other


def _version(admin, user_id) -> int:
    with admin.connect() as conn:
        return conn.execute(text("SELECT version FROM users WHERE id = :u"), {"u": user_id}).scalar_one()


def _patients(client: httpx.Client) -> int:
    return client.get("/api/v1/patients").status_code


def _warm(client: httpx.Client) -> None:
    for _ in range(2):
        assert client.get("/api/v1/auth/me").status_code == 200
        assert _patients(client) == 200


def _archive(owner: httpx.Client, admin, user_id) -> None:
    response = owner.post(f"/api/v1/staff/users/{user_id}/archive", json={"expected_version": _version(admin, user_id)})
    assert response.status_code == 200, response.status_code


def test_archive_same_worker_rejects_warm_cookie(workers, clinic) -> None:
    admin, seed = clinic
    recep = _login(workers["A"], seed["recep"]["email"])
    owner = _login(workers["A"], seed["owner"]["email"])
    response = recep.get("/api/v1/patients")
    assert response.status_code == 200 and len(response.json()["data"]) == 1
    _warm(recep)
    _archive(owner, admin, seed["recep"]["id"])
    assert recep.get("/api/v1/auth/me").status_code == 401
    assert _patients(recep) == 401


@pytest.mark.parametrize("warm_on,revoke_on", [("A", "B"), ("B", "A")])
def test_archive_cross_worker_rejects_warm_cookie(workers, clinic, warm_on, revoke_on) -> None:
    admin, seed = clinic
    recep = _login(workers[warm_on], seed["recep"]["email"])
    owner = _login(workers[revoke_on], seed["owner"]["email"])
    _warm(recep)
    _archive(owner, admin, seed["recep"]["id"])
    assert _patients(recep) == 401
    assert recep.get("/api/v1/auth/me").status_code == 401
    # The peer's session on the same worker is untouched.
    peer = _login(workers[warm_on], seed["peer"]["email"])
    assert _patients(peer) == 200


def test_suspend_cross_worker_rejects_warm_cookie(workers, clinic) -> None:
    admin, seed = clinic
    recep = _login(workers["A"], seed["recep"]["email"])
    owner = _login(workers["B"], seed["owner"]["email"])
    _warm(recep)
    response = owner.post(f"/api/v1/staff/users/{seed['recep']['id']}/status", json={"status": "suspended", "expected_version": _version(admin, seed["recep"]["id"])})
    assert response.status_code == 200, response.status_code
    assert _patients(recep) == 401


def test_password_reset_cross_worker_rejects_warm_cookie(workers, clinic) -> None:
    _, seed = clinic
    recep = _login(workers["A"], seed["recep"]["email"])
    owner = _login(workers["B"], seed["owner"]["email"])
    _warm(recep)
    issued = owner.post(f"/api/v1/staff/users/{seed['recep']['id']}/manual-reset", json={"reason": "identity verified in person"})
    assert issued.status_code == 201, issued.status_code
    assert _patients(recep) == 200  # issuing a link alone does not end sessions
    token = issued.json()["data"]["setup_url"].split("token=", 1)[1]
    consumed = httpx.post(f"{workers['B']}/api/v1/auth/manual-reset/consume", json={"token": token, "new_password": "RevocationPass2!"}, headers={"Origin": _ORIGIN})
    assert consumed.status_code == 200, consumed.status_code
    assert _patients(recep) == 401
    assert _patients(_login(workers["A"], seed["recep"]["email"], "RevocationPass2!")) == 200


def test_revoke_other_sessions_cross_worker(workers, clinic) -> None:
    _, seed = clinic
    laptop = _login(workers["A"], seed["recep"]["email"])
    phone = _login(workers["B"], seed["recep"]["email"])
    _warm(laptop)
    assert phone.post("/api/v1/auth/sessions/revoke-others").status_code == 200
    assert _patients(laptop) == 401
    assert _patients(phone) == 200


def test_role_change_revokes_and_next_login_gets_new_privileges(workers, clinic) -> None:
    admin, seed = clinic
    manager = _login(workers["A"], seed["manager"]["email"])
    owner = _login(workers["B"], seed["owner"]["email"])
    for _ in range(2):
        assert manager.get("/api/v1/staff/users").status_code == 200  # warms staff.read on A
    with admin.connect() as conn:
        receptionist = conn.execute(text("SELECT id FROM roles WHERE clinic_id IS NULL AND name = 'receptionist'")).scalar_one()
    response = owner.put(f"/api/v1/staff/users/{seed['manager']['id']}/roles", json={"role_ids": [str(receptionist)]})
    assert response.status_code == 200, response.status_code
    assert manager.get("/api/v1/staff/users").status_code == 401
    relogin = _login(workers["A"], seed["manager"]["email"])
    assert relogin.get("/api/v1/staff/users").status_code == 403
    assert _patients(relogin) == 200


def test_expired_session_is_rejected(workers, clinic) -> None:
    admin, seed = clinic
    recep = _login(workers["A"], seed["recep"]["email"])
    _warm(recep)
    with admin.begin() as conn:
        conn.execute(text("UPDATE sessions SET idle_expires_at = now() - interval '1 second' WHERE user_id = :u"), {"u": seed["recep"]["id"]})
    assert _patients(recep) == 401
    assert _patients(_on(recep, workers["B"])) == 401


def test_database_unreachable_fails_closed(workers, clinic) -> None:
    _, seed = clinic
    recep = _login(workers["A"], seed["recep"]["email"])
    _warm(recep)
    # A worker that cannot reach PostgreSQL must refuse a cookie that is valid in the database.
    proc, base = _start_worker(f"postgresql+psycopg://healthcare_runtime:x@127.0.0.1:{_free_port()}/{workers['db']}")
    try:
        status = _patients(_on(recep, base))
    finally:
        _stop(proc)
    assert status >= 500 or status == 401


def test_failed_archive_transaction_keeps_session_and_user_intact(workers, clinic) -> None:
    admin, seed = clinic
    recep = _login(workers["A"], seed["recep"]["email"])
    owner = _login(workers["B"], seed["owner"]["email"])
    _warm(recep)
    response = owner.post(f"/api/v1/staff/users/{seed['recep']['id']}/archive", json={"expected_version": _version(admin, seed["recep"]["id"]) + 1})
    assert response.status_code == 409
    with admin.connect() as conn:
        row = conn.execute(text("""
            SELECT u.status, u.archived_at,
                   (SELECT COUNT(*) FROM sessions s WHERE s.user_id = u.id AND s.revoked_at IS NULL) AS live
            FROM users u WHERE u.id = :u
        """), {"u": seed["recep"]["id"]}).mappings().one()
    assert (row["status"], row["archived_at"], row["live"]) == ("active", None, 1)
    assert _patients(recep) == 200
