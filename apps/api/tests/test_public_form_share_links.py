"""Per-clinic public form links: clinic branding, tenant isolation, and rotation."""
from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from app.db.tenant import set_tenant_context

pytestmark = pytest.mark.integration


def _database_urls() -> tuple[str, str]:
    admin_url = os.getenv("TEST_ADMIN_DATABASE_URL")
    runtime_url = os.getenv("TEST_DATABASE_URL")
    if not admin_url or not runtime_url:
        pytest.skip("PostgreSQL integration URLs are not configured")
    return admin_url, runtime_url


def test_share_slug_is_clinic_branded_isolated_and_rotates() -> None:
    admin_url, runtime_url = _database_urls()
    admin = create_engine(admin_url)
    runtime = create_engine(runtime_url)
    clinic_a, clinic_b = uuid4(), uuid4()
    form_a, form_b = uuid4(), uuid4()
    user_a = uuid4()
    slug_a, slug_b = f"a-{uuid4().hex}", f"b-{uuid4().hex}"
    rotated_a = f"a-{uuid4().hex}"
    try:
        with admin.begin() as c:
            c.execute(text("INSERT INTO clinics (id, name, slug, address_line, phone, email) VALUES (:id, 'Clinic A', :slug, '1 A Street', '+92 300 1111111', 'a@clinic.test')"), {"id": clinic_a, "slug": f"clinic-a-{clinic_a}"})
            c.execute(text("INSERT INTO clinics (id, name, slug) VALUES (:id, 'Clinic B', :slug)"), {"id": clinic_b, "slug": f"clinic-b-{clinic_b}"})
            c.execute(text("INSERT INTO users (id, clinic_id, normalized_email, display_name, password_hash, status) VALUES (:id, :c, :e, 'Owner A', 'x', 'active')"), {"id": user_a, "c": clinic_a, "e": f"owner-{user_a}@example.test"})
            c.execute(text("""
                INSERT INTO website_forms (id, clinic_id, name, fields, action, success_message, public_slug)
                VALUES (:id, :c, 'Book a visit', :fields, 'lead', 'Thanks!', :slug)
            """), {"id": form_a, "c": clinic_a, "slug": slug_a, "fields": '[{"key":"name","label":"Full name","type":"text","required":true,"options":[],"maps_to":"full_name"}]'})
            c.execute(text("""
                INSERT INTO website_forms (id, clinic_id, name, fields, action, success_message, public_slug)
                VALUES (:id, :c, 'Other form', :fields, 'lead', 'Thanks!', :slug)
            """), {"id": form_b, "c": clinic_b, "slug": slug_b, "fields": '[{"key":"name","label":"Full name","type":"text","required":true,"options":[],"maps_to":"full_name"}]'})

        public_sql = text("""
            SELECT f.id, f.name, f.success_message,
                   c.name AS clinic_name, c.address_line AS clinic_address,
                   c.phone AS clinic_phone, c.email AS clinic_email
            FROM website_forms f JOIN clinics c ON c.id = f.clinic_id
            WHERE f.clinic_id = :c AND f.public_slug = :slug AND f.status = 'active'
        """)
        with runtime.begin() as c:
            set_tenant_context(c, clinic_a, user_a)
            row = c.execute(public_sql, {"c": clinic_a, "slug": slug_a}).mappings().one()
            assert row["clinic_name"] == "Clinic A"
            assert row["clinic_address"] == "1 A Street"
            assert row["clinic_phone"] == "+92 300 1111111"
            assert row["clinic_email"] == "a@clinic.test"
            # RLS: clinic A cannot resolve clinic B's share slug, even with the exact value.
            assert c.execute(public_sql, {"c": clinic_a, "slug": slug_b}).one_or_none() is None

        # Rotating the slug must invalidate the previous link.
        with admin.begin() as c:
            c.execute(text("UPDATE website_forms SET public_slug = :new WHERE id = :id"), {"new": rotated_a, "id": form_a})
        with runtime.begin() as c:
            set_tenant_context(c, clinic_a, user_a)
            assert c.execute(public_sql, {"c": clinic_a, "slug": slug_a}).one_or_none() is None
            assert c.execute(public_sql, {"c": clinic_a, "slug": rotated_a}).mappings().one()["name"] == "Book a visit"
    finally:
        with admin.begin() as c:
            c.execute(text("DELETE FROM website_forms WHERE clinic_id IN (:a, :b)"), {"a": clinic_a, "b": clinic_b})
            c.execute(text("DELETE FROM users WHERE clinic_id IN (:a, :b)"), {"a": clinic_a, "b": clinic_b})
            c.execute(text("DELETE FROM clinics WHERE id IN (:a, :b)"), {"a": clinic_a, "b": clinic_b})
