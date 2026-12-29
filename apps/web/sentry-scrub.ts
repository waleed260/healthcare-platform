import type { ErrorEvent } from "@sentry/nextjs";

const SENSITIVE_EXTRA_KEYS = new Set(["body", "token", "password", "authorization", "cookie", "csrf"]);

// Clinic data is confidential: collect no user identity, cookies, headers,
// bodies, query strings, DB payloads or local variables.
export const sentryDataCollection = {
  userInfo: false,
  cookies: false,
  httpHeaders: false,
  httpBodies: [],
  urlQueryParams: false,
  graphQL: { document: false, variables: false },
  genAI: { inputs: false, outputs: false },
  mcp: { inputs: false, outputs: false },
  databaseQueryData: false,
  queues: false,
  stackFrameVariables: false,
};

// Drop identity and request data before an event leaves the browser or server.
export function scrubSentryEvent(event: ErrorEvent): ErrorEvent {
  delete event.user;
  delete event.breadcrumbs;
  const request = event.request;
  if (request) {
    delete request.data;
    delete request.cookies;
    delete request.headers;
    delete request.query_string;
  }
  if (event.extra) {
    event.extra = Object.fromEntries(
      Object.entries(event.extra).filter(([key]) => !SENSITIVE_EXTRA_KEYS.has(key.toLowerCase())),
    );
  }
  return event;
}
