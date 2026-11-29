"use client";

import Link from "next/link";
import { useState } from "react";
import type { FormEvent } from "react";
import styles from "./signup.module.css";

// Public, unauthenticated clinic signup. Submitting creates a PENDING request only —
// no clinic, no account, no session. A Platform Super Admin reviews it; on approval the
// owner receives a secure setup link. The response never reveals whether an email already
// has an account. No password is collected here.
const CLINIC_TYPES = ["General practice", "Dental", "Dermatology / Aesthetics", "Hair transplant", "Physiotherapy", "Multi-specialty", "Other"];

const STEPS = [
  ["01", "Tell us about your clinic", "Name, owner and a way to reach you."],
  ["02", "We review the request", "A platform administrator checks every clinic."],
  ["03", "Owner gets a secure link", "Set a password and open the workspace."],
];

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

  return <main className={styles.page}>
    <div className={styles.shell}>
      <header className={styles.header}>
        <Link className="wordmark" href="/">care<span>/</span>fully</Link>
        <p className={styles.headerNote}>Already have a workspace? <Link href="/login">Sign in</Link></p>
      </header>

      <section className={styles.card}>
        <div className={styles.intro}>
          <div>
            <p className={styles.eyebrow}>NEW CLINIC</p>
            <h1 className={styles.title}>{reference ? <>Request <em>received.</em></> : <>Bring your clinic<br /><em>on board.</em></>}</h1>
            <p className={styles.lede}>{reference
              ? "Thanks — an administrator will review your request before any account is activated."
              : "Tell us about your clinic. We review every request before activating an account — you will not be charged or signed in yet."}</p>
          </div>

          <ol className={styles.steps}>
            {STEPS.map(([number, label, detail]) => <li key={number}>
              <span className={styles.stepNumber}>{number}</span>
              <span><strong>{label}</strong><small>{detail}</small></span>
            </li>)}
          </ol>
        </div>

        <div className={styles.panel}>
          {reference ? <div className={styles.success}>
            <span className={styles.successMark} aria-hidden="true">✓</span>
            <h2>Your request is in review</h2>
            <p className={styles.panelText}>Keep this reference to check your request later. If this email was already submitted, the earlier request stays under review — use the reference from that first submission:</p>
            <p className={styles.reference}>{reference}</p>
            <p className={styles.panelText}>No clinic or account is active yet. When an administrator approves your request, the owner will receive a secure link to set a password and sign in.</p>
            <Link className={styles.submit} href="/login">Go to sign in <span>→</span></Link>
          </div> : <form className={styles.form} onSubmit={submit}>
            <div className={styles.formHead}>
              <h2>Clinic details</h2>
              <p>Fields marked optional can be added later.</p>
            </div>

            <div className={styles.grid}>
              <label className={`${styles.field} ${styles.full}`} htmlFor="clinic_name">
                <span>Clinic / business name</span>
                <input id="clinic_name" name="clinic_name" required minLength={2} maxLength={200} autoComplete="organization" placeholder="ABC Medical Center" />
              </label>

              <label className={`${styles.field} ${styles.full}`} htmlFor="owner_name">
                <span>Owner full name</span>
                <input id="owner_name" name="owner_name" required maxLength={200} autoComplete="name" placeholder="Dr Jane Smith" />
              </label>

              <label className={`${styles.field} ${styles.full}`} htmlFor="email">
                <span>Owner email</span>
                <input id="email" name="email" type="email" required autoComplete="email" maxLength={320} placeholder="owner@clinic.com" />
              </label>

              <label className={styles.field} htmlFor="contact_number">
                <span>Contact number <em>Optional</em></span>
                <input id="contact_number" name="contact_number" type="tel" maxLength={40} autoComplete="tel" placeholder="+92 300 1234567" />
              </label>

              <label className={styles.field} htmlFor="clinic_type">
                <span>Clinic type <em>Optional</em></span>
                <span className={styles.selectWrap}>
                  <select id="clinic_type" name="clinic_type" defaultValue="">
                    <option value="">Select a type…</option>
                    {CLINIC_TYPES.map((t) => <option key={t} value={t}>{t}</option>)}
                  </select>
                </span>
              </label>
            </div>

            {error && <p className={styles.error} role="alert">{error}</p>}

            <button className={styles.submit} type="submit" disabled={submitting}>{submitting ? "Submitting…" : "Request access"} <span aria-hidden="true">→</span></button>
            <p className={styles.panelText}>Submitting does not create an account, charge you, or sign you in. An administrator reviews every request. Already have a workspace? <Link className={styles.textLink} href="/login">Sign in</Link>.</p>
          </form>}
        </div>
      </section>

      <p className={styles.footer}>Care/fully · Secure clinic onboarding</p>
    </div>
  </main>;
}
