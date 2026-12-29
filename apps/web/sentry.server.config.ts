import * as Sentry from "@sentry/nextjs";
import { scrubSentryEvent, sentryDataCollection } from "./sentry-scrub";

const dsn = process.env.NEXT_PUBLIC_SENTRY_DSN || process.env.SENTRY_DSN;

Sentry.init({
  dsn,
  dataCollection: sentryDataCollection,
  tracesSampleRate: process.env.NODE_ENV === "production" ? 0.1 : 1.0,
  integrations: [Sentry.serveTunnelIntegration()],
  beforeSend: scrubSentryEvent,
  _experiments: { agentSetupComplete: true },
});
