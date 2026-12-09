"use client";
import { useState, type FormEvent } from "react";
import Link from "next/link";
import { ArrowRight, LockKeyhole, ArrowUpRight } from "lucide-react";
import { api, ApiError, errorMessage } from "@/lib/api";
import { copy } from "@/lib/i18n";
import { Button, ErrorNotice, Spinner, Wordmark } from "./ui";
export type SessionCheck = {
  authenticated: boolean;
  cookie_received?: boolean;
};
export function Login({
  onLogin,
  mode = "login",
}: {
  onLogin: () => Promise<SessionCheck>;
  mode?: "login" | "signup";
}) {
  const signup = mode === "signup";
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    // Read the native field: autofill need not emit a React change event.
    const form = event.currentTarget;
    const fields = new FormData(form);
    const email = fields.get("email");
    const password = fields.get("password");
    const inviteCode = fields.get("invite_code");
    if (typeof email !== "string" || !email.trim()) {
      setError(copy.login.emailRequired);
      return;
    }
    if (typeof password !== "string" || !password) {
      setError(copy.login.placeholder);
      return;
    }
    if (signup && password.length < 12) {
      setError(copy.login.passwordShort);
      return;
    }
    if (signup && (typeof inviteCode !== "string" || !inviteCode.trim())) {
      setError(copy.login.inviteRequired);
      return;
    }
    setBusy(true);
    setError("");
    try {
      await api(signup ? "/api/signup" : "/api/login", {
        method: "POST",
        body: signup
          ? { email, password, invite_code: inviteCode }
          : { email, password },
      });
      const session = await onLogin();
      if (!session.authenticated) {
        throw new ApiError(
          409,
          session.cookie_received === false
            ? copy.login.cookieMissing
            : session.cookie_received === true
              ? copy.login.cookieRejected
              : copy.login.sessionMissing,
        );
      }
      form.reset();
    } catch (e) {
      const status = e instanceof ApiError ? e.status : 0;
      setError(
        status === 429
          ? copy.login.rateLimit
          : signup && status === 403
            ? copy.login.inviteInvalid
            : signup && status === 409
              ? copy.login.emailTaken
              : signup && status === 422
                ? copy.login.signupInvalid
                : status === 401 || status === 403
                  ? copy.login.invalid
                  : errorMessage(e),
      );
    } finally {
      setBusy(false);
    }
  }
  return (
    <main className="login-page">
      <div className="login-art">
        <a href="/" className="brand" aria-label={copy.brand}>
          <Wordmark />
        </a>
        <div className="track-art" aria-hidden="true">
          <div />
          <div />
          <div />
          <div />
          <div />
          <span>
            <ArrowUpRight strokeWidth={1} />
          </span>
        </div>
        <div className="art-caption">
          <p className="eyebrow">{copy.login.strap}</p>
          <p>{copy.login.caption}</p>
        </div>
      </div>
      <div className="login-panel">
        <div className="login-mobile-brand brand" aria-label={copy.brand}>
          <Wordmark />
        </div>
        <div className="login-form-wrap">
          <p className="eyebrow">{copy.login.eyebrow}</p>
          <h1>{signup ? copy.login.signupTitle : copy.login.title}</h1>
          <p className="login-description">{copy.login.description}</p>
          <form onSubmit={submit}>
            <label htmlFor="email">{copy.login.email}</label>
            <div className="password-field">
              <input
                id="email"
                name="email"
                type="email"
                autoComplete="email"
                placeholder={copy.login.emailPlaceholder}
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                maxLength={254}
                required
                style={{ paddingLeft: 12 }}
              />
            </div>
            <label htmlFor="password">{copy.login.password}</label>
            <div className="password-field">
              <LockKeyhole size={16} aria-hidden="true" />
              <input
                id="password"
                name="password"
                type="password"
                autoComplete={signup ? "new-password" : "current-password"}
                placeholder={copy.login.placeholder}
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                maxLength={1024}
                required
                aria-invalid={!!error}
                aria-describedby={error ? "login-error" : undefined}
              />
            </div>
            {signup && (
              <>
                <label htmlFor="invite_code">{copy.login.inviteCode}</label>
                <div className="password-field">
                  <input
                    id="invite_code"
                    name="invite_code"
                    type="text"
                    autoComplete="off"
                    placeholder={copy.login.invitePlaceholder}
                    autoCapitalize="none"
                    autoCorrect="off"
                    spellCheck={false}
                    maxLength={1024}
                    required
                    style={{ paddingLeft: 12 }}
                  />
                </div>
              </>
            )}
            {error && (
              <div id="login-error">
                <ErrorNotice message={error} />
              </div>
            )}
            <Button type="submit" disabled={busy} className="login-submit">
              {busy
                ? copy.login.submitting
                : signup
                  ? copy.login.signupSubmit
                  : copy.login.submit}
              {busy ? (
                <Spinner className="login-spinner" />
              ) : (
                <ArrowRight size={16} aria-hidden="true" />
              )}
            </Button>
          </form>
          <p className="login-footer">
            {signup ? copy.login.haveAccount : copy.login.noAccount}{" "}
            <Link href={signup ? "/" : "/signup"}>
              {signup ? copy.login.signInLink : copy.login.signupLink}
            </Link>
          </p>
          <p className="login-footer">{copy.login.footer}</p>
        </div>
        <div className="login-security">
          <LockKeyhole size={13} aria-hidden="true" />
          {copy.login.secure}
        </div>
      </div>
    </main>
  );
}
