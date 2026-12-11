"use client";

import { FormEvent, useEffect, useState } from "react";
import { useParams } from "next/navigation";

type Field = { key: string; label: string; type: string; required: boolean; options: string[] };
type SharedForm = {
  id: string;
  name: string;
  fields: Field[];
  success_message: string;
  clinic_name: string;
  clinic_logo_media_id: string | null;
  clinic_address: string | null;
  clinic_phone: string | null;
  clinic_email: string | null;
  primary_color: string | null;
};

export default function SharedFormPage() {
  const params = useParams<{ clinicSlug: string; formSlug: string }>();
  const clinicSlug = params?.clinicSlug ?? "";
  const formSlug = params?.formSlug ?? "";
  const [form, setForm] = useState<SharedForm | null>(null);
  const [answers, setAnswers] = useState<Record<string, string | boolean>>({});
  const [state, setState] = useState<"loading" | "ready" | "sending" | "sent" | "missing">("loading");
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    if (!clinicSlug || !formSlug) return;
    let active = true;
    void fetch(`/api/v1/public/sites/slug/${encodeURIComponent(clinicSlug)}/forms/by-slug/${encodeURIComponent(formSlug)}`, { cache: "no-store" })
      .then(async (response) => {
        if (!response.ok) throw new Error("missing");
        const payload = await response.json();
        if (active) { setForm(payload.data as SharedForm); setState("ready"); }
      })
      .catch(() => { if (active) setState("missing"); });
    return () => { active = false; };
  }, [clinicSlug, formSlug]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!form) return;
    setState("sending");
    setMessage(null);
    try {
      const response = await fetch(`/api/v1/public/sites/slug/${encodeURIComponent(clinicSlug)}/forms/by-slug/${encodeURIComponent(formSlug)}/submit`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() },
        body: JSON.stringify({ answers }),
      });
      const payload = await response.json() as { data?: { message?: string }; error?: { message?: string } };
      if (!response.ok) throw new Error(payload.error?.message ?? "We could not send your message.");
      setMessage(payload.data?.message ?? form.success_message);
      setState("sent");
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : "We could not send your message.");
      setState("ready");
    }
  }

  if (state === "missing") {
    return <main className="pf-page"><section className="pf-card"><h1>Form not available</h1><p>This link may have been rotated or the form closed. Please contact the clinic for a new link.</p></section></main>;
  }
  if (state === "loading" || !form) {
    return <main className="pf-page"><section className="pf-card"><p role="status">Loading form…</p></section></main>;
  }

  const accent = /^#[0-9a-f]{6}$/i.test(form.primary_color ?? "") ? form.primary_color! : "#274c42";
  const set = (key: string, value: string | boolean) => setAnswers((current) => ({ ...current, [key]: value }));
  const contact = [form.clinic_address, form.clinic_phone, form.clinic_email].filter(Boolean).join(" · ");

  return (
    <main className="pf-page" style={{ ["--pf-accent" as string]: accent }}>
      <section className="pf-card">
        <header className="pf-letterhead">
          {form.clinic_logo_media_id && (
            <img className="pf-logo" src={`/api/v1/public/sites/slug/${encodeURIComponent(clinicSlug)}/logo`} alt="" />
          )}
          <div>
            <p className="pf-clinic">{form.clinic_name}</p>
            {contact && <p className="pf-contact">{contact}</p>}
          </div>
        </header>
        <h1 className="pf-title">{form.name}</h1>
        {state === "sent" ? (
          <div className="pf-success" role="status">
            <strong>{message}</strong>
            <p>{form.clinic_name} will be in touch.</p>
          </div>
        ) : (
          <form className="pf-form" onSubmit={submit}>
            {form.fields.map((field) => field.type === "consent" || field.type === "checkbox" ? (
              <label key={field.key} className="pf-check">
                <input type="checkbox" required={field.required} checked={answers[field.key] === true} onChange={(event) => set(field.key, event.target.checked)} />
                <span>{field.label}</span>
              </label>
            ) : (
              <label key={field.key} className="pf-field">
                <span>{field.label}{field.required ? " *" : ""}</span>
                {field.type === "textarea"
                  ? <textarea rows={4} maxLength={2000} required={field.required} onChange={(event) => set(field.key, event.target.value)} />
                  : field.type === "dropdown"
                    ? <select required={field.required} defaultValue="" onChange={(event) => set(field.key, event.target.value)}><option value="">Select…</option>{field.options.map((option) => <option key={option}>{option}</option>)}</select>
                    : <input type={field.type === "email" ? "email" : field.type === "phone" ? "tel" : field.type === "date" ? "date" : "text"} maxLength={320} required={field.required} onChange={(event) => set(field.key, event.target.value)} />}
              </label>
            ))}
            {message && <p className="pf-error" role="alert">{message}</p>}
            <button className="pf-submit" type="submit" disabled={state === "sending"}>{state === "sending" ? "Sending…" : "Send"} <span>→</span></button>
            <p className="pf-foot">Shared securely by {form.clinic_name}.</p>
          </form>
        )}
      </section>
    </main>
  );
}
