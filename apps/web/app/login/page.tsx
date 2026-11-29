"use client";

import Link from "next/link";
import { FormEvent, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { csrfToken, safeNextPath } from "../(authenticated)/_lib/client";
import styles from "../auth.module.css";

type Phase = "login" | "mfa" | "enroll";

async function freshCsrf(): Promise<string> {
  try {
    const r = await fetch("/api/v1/auth/csrf", { method: "POST", credentials: "include" });
    const body = await r.json().catch(() => null) as { data?: { csrf_token?: string } } | null;
    return body?.data?.csrf_token ?? csrfToken();
  } catch { return csrfToken(); }
}

async function apiMessage(response: Response): Promise<string> {
  const payload = await response.json().catch(() => null) as { error?: { message?: string } } | null;
  return payload?.error?.message ?? (response.status === 401 ? "Your credentials or verification code are not correct." : "Something went wrong. Try again shortly.");
}

async function checkServerReady(): Promise<boolean> {
  try {
    const r = await fetch("/health/ready", { cache: "no-store", signal: AbortSignal.timeout(5000) });
    return r.ok;
  } catch { return false; }
}

export default function LoginPage() {
  const router = useRouter();

  const nextPath = safeNextPath(
    typeof window === "undefined" ? null : new URLSearchParams(window.location.search).get("next"),
  );
  const [phase, setPhase] = useState<Phase>("login");
  const [recovery, setRecovery] = useState(false);
  const [enrollment, setEnrollment] = useState<{ secret: string; recovery_codes: string[] } | null>(null);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [googleEnabled, setGoogleEnabled] = useState(false);
  const [serverReady, setServerReady] = useState<boolean | null>(null);
  const pollRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  async function beginEnrollment() {
    const token = await freshCsrf();
    const enrollmentResponse = await fetch("/api/v1/auth/mfa/enroll", { method: "POST", headers: { "X-CSRF-Token": token }, credentials: "include" });
    if (!enrollmentResponse.ok) throw new Error(await apiMessage(enrollmentResponse));
    setEnrollment(await enrollmentResponse.json() as { secret: string; recovery_codes: string[] });
    setPhase("enroll");
  }

  useEffect(() => {
    let mounted = true;
    async function probe() {
      const ready = await checkServerReady();
      if (!mounted) return;
      setServerReady(ready);
      if (!ready) pollRef.current = setTimeout(probe, 3000);
      else {
        void fetch("/api/v1/auth/google/config", { cache: "no-store" }).then((r) => r.ok ? r.json() : null).then((p) => { if (mounted) setGoogleEnabled(p?.data?.enabled === true); }).catch(() => undefined);
      }
    }
    void probe();
    return () => { mounted = false; if (pollRef.current) clearTimeout(pollRef.current); };
  }, []);

  useEffect(() => {
    if (!serverReady) return;
    const outcome = new URLSearchParams(window.location.search).get("google");
    if (!outcome) return;
    window.history.replaceState(null, "", "/login");
    if (outcome === "ok") router.push(nextPath ?? "/dashboard");
    else if (outcome === "mfa") setPhase("mfa");
    else if (outcome === "enroll") void beginEnrollment().catch((reason) => setError(reason instanceof Error ? reason.message : "Unable to start MFA enrollment."));
    else setError(outcome === "no_account" ? "No active workspace account matches that Google email. Ask your clinic administrator for an invitation." : outcome === "unverified" ? "Google could not verify that email address." : "Google sign-in could not be completed. Try again.");
  }, [serverReady]);

  async function submitLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true); setError(null);
    try {
      const delays = [1500, 3000, 5000];
      let response: Response | null = null;
      for (let attempt = 0; attempt <= delays.length; attempt++) {
        response = await fetch("/api/v1/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "include", body: JSON.stringify({ email, password }) });
        if (response.status !== 503 || attempt === delays.length) break;
        await new Promise((r) => setTimeout(r, delays[attempt]));
      }
      if (!response || !response.ok) {
        if (response && response.status === 503) throw new Error("The clinic server is still starting up. Please wait a moment and try again.");
        throw new Error(response ? await apiMessage(response) : "Unable to reach the clinic server.");
      }
      const payload = await response.json() as { data: { mfa_required: boolean; mfa_enrollment_required: boolean } };
      if (payload.data.mfa_enrollment_required) {
        const token = await freshCsrf();
        const enrollmentResponse = await fetch("/api/v1/auth/mfa/enroll", { method: "POST", headers: { "X-CSRF-Token": token }, credentials: "include" });
        if (!enrollmentResponse.ok) throw new Error(await apiMessage(enrollmentResponse));
        const enrollmentPayload = await enrollmentResponse.json() as { secret: string; recovery_codes: string[] };
        setEnrollment(enrollmentPayload);
        setPhase("enroll");
      } else if (payload.data.mfa_required) setPhase("mfa"); else router.push(nextPath ?? "/dashboard");
    } catch (reason) {
      if (reason instanceof TypeError && reason.message.includes("fetch")) setError("Unable to reach the clinic server. It may still be starting up — please try again in a moment.");
      else setError(reason instanceof Error ? reason.message : "Unable to sign in.");
    }
    finally { setBusy(false); }
  }

  async function submitMfa(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true); setError(null);
    try {
      const token = await freshCsrf();
      const response = await fetch(`/api/v1/auth/mfa/${recovery ? "recover" : "verify"}`, { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": token }, credentials: "include", body: JSON.stringify({ code }) });
      if (!response.ok) throw new Error(await apiMessage(response));
      router.push(nextPath ?? "/dashboard");
    } catch (reason) { setError(reason instanceof Error ? reason.message : "Unable to verify this code."); }
    finally { setBusy(false); }
  }

  return <main className={styles.page}>
    <div className={styles.shell}>
      <header className={styles.header}>
        <Link className="wordmark" href="/">care<span>/</span>fully</Link>
        <p className={styles.headerNote}>New clinic? <Link href="/signup">Request access</Link></p>
      </header>

      <section className={styles.card}>
        <div className={styles.intro}>
          <div>
            <p className={styles.eyebrow}>SECURE CLINIC WORKSPACE</p>
            <h1 className={styles.title}>{phase === "login" ? <>Welcome<br /><em>back.</em></> : phase === "enroll" ? <>Secure your<br /><em>workspace.</em></> : <>One more<br /><em>step.</em></>}</h1>
            <p className={styles.lede}>{phase === "login" ? "Sign in to continue to your clinic workspace." : phase === "enroll" ? "Set up an authenticator before continuing. Save the recovery codes somewhere secure; they are shown only once." : recovery ? "Enter one unused recovery code to continue." : "Enter the verification code from your authenticator app."}</p>
          </div>

          <ul className={styles.trustList}>
            <li><span className={styles.trustCheck} aria-hidden="true">✓</span><span><strong>Encrypted session</strong><small>Credentials stay in an HttpOnly, CSRF-protected session.</small></span></li>
            <li><span className={styles.trustCheck} aria-hidden="true">✓</span><span><strong>Two-factor ready</strong><small>Authenticator and single-use recovery codes supported.</small></span></li>
            <li><span className={styles.trustCheck} aria-hidden="true">✓</span><span><strong>Tenant isolated</strong><small>Clinic data is separated at the database layer.</small></span></li>
          </ul>
        </div>

        <div className={styles.panel}>
          {serverReady === false && <div className={`${styles.notice} ${styles.noticeConnecting}`} role="status">Connecting to your clinic server… This usually takes about a minute after the system starts.</div>}
          {error && <div className={styles.error} role="alert">{error}</div>}

          {phase === "login" ? <form className={styles.form} onSubmit={submitLogin}>
            <div className={styles.formHead}>
              <h2>Sign in</h2>
              <p>Use the credentials issued to your clinic account.</p>
            </div>

            <div className={styles.grid}>
              <label className={`${styles.field} ${styles.full}`} htmlFor="email">
                <span>Clinic email</span>
                <input id="email" type="email" autoComplete="username" required value={email} onChange={(event) => setEmail(event.target.value)} />
              </label>
              <label className={`${styles.field} ${styles.full}`} htmlFor="password">
                <span>Password</span>
                <input id="password" type="password" autoComplete="current-password" required value={password} onChange={(event) => setPassword(event.target.value)} />
              </label>
            </div>

            <button className={styles.submit} type="submit" disabled={busy || serverReady === false}>{serverReady === false ? "Waiting for server…" : busy ? "Signing in…" : "Sign in"} <span aria-hidden="true">→</span></button>

            {googleEnabled && <button className={styles.googleButton} type="button" disabled={serverReady === false} onClick={() => window.location.assign("/api/v1/auth/google/start")}>
              <span className={styles.googleMark} aria-hidden="true">G</span>
              Continue with Google
              <span aria-hidden="true">→</span>
            </button>}

            <p className={styles.panelText}>Forgot your password? Contact your clinic administrator. This workspace does not send recovery email or SMS.</p>
          </form> : phase === "enroll" ? <div className={styles.form}>
            <div className={styles.formHead}>
              <h2>Set up two-factor authentication</h2>
              <p>Add the secret to your authenticator app, then confirm with a code.</p>
            </div>

            <div className={styles.codeGroup}>
              <div className={styles.codeBlock}><span>Authenticator secret</span><code>{enrollment?.secret}</code></div>
              <div className={styles.codeBlock}><span>Recovery codes</span><code>{enrollment?.recovery_codes.join("\n")}</code></div>
            </div>

            <form className={styles.form} onSubmit={submitMfa}>
              <label className={`${styles.field} ${styles.full}`} htmlFor="code">
                <span>First authenticator code</span>
                <input className={styles.codeInput} id="code" inputMode="numeric" autoComplete="one-time-code" minLength={6} required value={code} onChange={(event) => setCode(event.target.value)} />
              </label>
              <button className={styles.submit} type="submit" disabled={busy}>{busy ? "Checking…" : "Verify and continue"} <span aria-hidden="true">→</span></button>
            </form>
          </div> : <form className={styles.form} onSubmit={submitMfa}>
            <div className={styles.formHead}>
              <h2>{recovery ? "Use a recovery code" : "Two-factor verification"}</h2>
              <p>{recovery ? "Enter one unused recovery code to continue." : "Open your authenticator app and enter the current code."}</p>
            </div>

            <label className={`${styles.field} ${styles.full}`} htmlFor="code">
              <span>{recovery ? "Recovery code" : "Authenticator code"}</span>
              <input className={styles.codeInput} id="code" inputMode="numeric" autoComplete="one-time-code" minLength={recovery ? 8 : 6} required value={code} onChange={(event) => setCode(event.target.value)} />
            </label>

            <button className={styles.submit} type="submit" disabled={busy}>{busy ? "Checking…" : "Continue"} <span aria-hidden="true">→</span></button>
            <button className={styles.switchButton} type="button" onClick={() => { setRecovery(!recovery); setCode(""); }}>{recovery ? "Use authenticator code" : "Use a recovery code"}</button>
          </form>}

          <p className={styles.panelFooter}><Link href="/">Return to carefully</Link></p>
        </div>
      </section>
    </div>
  </main>;
}
