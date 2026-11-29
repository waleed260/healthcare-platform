"use client";

import Link from "next/link";
import { useState } from "react";
import type { FormEvent } from "react";

// Public, unauthenticated clinic signup. Submitting creates a PENDING request only —
// no clinic, no account, no session. A Platform Super Admin reviews it; on approval the
// owner receives a secure setup link. The response never reveals whether an email already
// has an account. No password is collected here.
const CLINIC_TYPES = ["General practice", "Dental", "Dermatology / Aesthetics", "Hair transplant", "Physiotherapy", "Multi-specialty", "Other"];

export default function SignupPage() {
  const [submitting, setSubmitting] = useState(false);
  const [reference, setReference] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const tz = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; } catch { return "UTC"; } })();
    const body = {
      clinic_name: String(form.get("clinic_name") ?? "").trim(),
      owner_name: String(form.get("owner_name") ?? "").trim(),
      email: String(form.get("email") ?? "").trim(),
      contact_number: String(form.get("contact_number") ?? "").trim() || null,
      clinic_type: String(form.get("clinic_type") ?? "").trim() || null,
      timezone: tz,
    };
    setSubmitting(true);
    setError(null);
    try {
      const response = await fetch("/api/v1/public/signup-requests", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        cache: "no-store",
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok && response.status !== 202) {
        throw new Error(payload?.error?.message ?? "Your request could not be submitted. Please try again.");
      }
      setReference(payload?.data?.reference ?? "received");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Your request could not be submitted.");
    } finally {
      setSubmitting(false);
    }
  }

  return <main className="auth-page"><div className="auth-panel">
    <Link className="wordmark" href="/">care<span>/</span>fully</Link>
    <div className="auth-copy">
      <p className="eyebrow">NEW CLINIC</p>
      <h1>{reference ? <>Request <em>received.</em></> : <>Bring your clinic <em>on board.</em></>}</h1>
      <p>{reference
        ? "Thanks — an administrator will review your request before any account is activated."
        : "Tell us about your clinic. We review every request before activating an account — you will not be charged or signed in yet."}</p>
    </div>
    {reference
      ? <div className="auth-form">
          <p className="auth-help">Keep this reference to check your request later. If this email was already submitted, the earlier request stays under review — use the reference from that first submission:</p>
          <p className="auth-help" style={{ fontFamily: "'DM Mono', ui-monospace, monospace", wordBreak: "break-all", fontSize: 13 }}>{reference}</p>
          <p className="auth-help">No clinic or account is active yet. When an administrator approves your request, the owner will receive a secure link to set a password and sign in.</p>
          <Link className="button button-secondary auth-submit" href="/login">Go to sign in <span>→</span></Link>
        </div>
      : <form className="auth-form" onSubmit={submit}>
          <label htmlFor="clinic_name">Clinic / business name<input id="clinic_name" name="clinic_name" required minLength={2} maxLength={200} placeholder="ABC Medical Center" /></label>
          <label htmlFor="owner_name">Owner full name<input id="owner_name" name="owner_name" required maxLength={200} autoComplete="name" placeholder="Dr Jane Smith" /></label>
          <label htmlFor="email">Owner email<input id="email" name="email" type="email" required autoComplete="email" maxLength={320} placeholder="owner@clinic.com" /></label>
          <label htmlFor="contact_number">Contact number <span className="field-optional">optional</span><input id="contact_number" name="contact_number" type="tel" maxLength={40} autoComplete="tel" placeholder="+92 300 1234567" /></label>
          <label htmlFor="clinic_type">Clinic type <span className="field-optional">optional</span>
            <select id="clinic_type" name="clinic_type" defaultValue="">
              <option value="">Select a type…</option>
              {CLINIC_TYPES.map((t) => <option key={t} value={t}>{t}</option>)}
            </select>
          </label>
          {error && <p className="auth-help" role="alert">{error}</p>}
          <button className="button button-primary auth-submit" type="submit" disabled={submitting}>{submitting ? "Submitting…" : "Request access"} <span>→</span></button>
          <p className="auth-help">Submitting does not create an account, charge you, or sign you in. An administrator reviews every request. Already have a workspace? <Link className="text-link" href="/login">Sign in</Link>.</p>
        </form>}
  </div></main>;
}
