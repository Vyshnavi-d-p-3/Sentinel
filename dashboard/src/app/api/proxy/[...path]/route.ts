/**
 * Server-side proxy to the Sentinel backend.
 *
 * Why this exists rather than a Next rewrite plus a client-side key:
 *
 * 1. `NEXT_PUBLIC_*` values are inlined into the browser bundle at build time.
 *    Sending the backend API key that way hands it to anyone who loads the
 *    dashboard and opens devtools. `SENTINEL_API_KEY` is read here, on the
 *    server, and never reaches the client.
 * 2. The previous `/health` rewrite was shadowed by the `/health` page, so that
 *    request returned HTML instead of JSON. Routing every backend call through
 *    one explicit prefix removes the collision.
 *
 * The proxy forwards method, query string, body and content type, and returns
 * the backend's status and body unchanged so client error handling is unaffected.
 */

import { NextRequest } from "next/server";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const BACKEND_URL = process.env.API_URL || process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const API_KEY = process.env.SENTINEL_API_KEY || "";
const TIMEOUT_MS = Number(process.env.API_PROXY_TIMEOUT_MS || 25_000);

/** Headers worth passing through. Everything else is dropped deliberately. */
const FORWARDED_REQUEST_HEADERS = ["content-type", "accept"];
const FORWARDED_RESPONSE_HEADERS = ["content-type", "x-request-id"];

const PREFIX = "/api/proxy";

/**
 * Rebuild the upstream URL from the request path rather than the matched
 * segments. Segments drop a trailing slash, and FastAPI answers a missing
 * trailing slash with a 307 whose Location points at the backend origin — which
 * the browser cannot follow through this proxy. Preserving the path verbatim
 * avoids the round trip entirely.
 */
function targetUrl(req: NextRequest): string {
  const pathname = req.nextUrl.pathname;
  const rest = pathname.startsWith(PREFIX) ? pathname.slice(PREFIX.length) : pathname;
  const search = req.nextUrl.search || "";
  return `${BACKEND_URL.replace(/\/$/, "")}${rest}${search}`;
}

async function forward(req: NextRequest): Promise<Response> {
  const headers = new Headers();
  for (const name of FORWARDED_REQUEST_HEADERS) {
    const value = req.headers.get(name);
    if (value) headers.set(name, value);
  }
  if (API_KEY) headers.set("X-API-Key", API_KEY);

  const hasBody = !["GET", "HEAD"].includes(req.method);
  let body: string | undefined;
  if (hasBody) {
    body = await req.text();
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);
  try {
    const upstream = await fetch(targetUrl(req), {
      method: req.method,
      headers,
      body,
      signal: controller.signal,
      cache: "no-store",
    });

    const out = new Headers();
    for (const name of FORWARDED_RESPONSE_HEADERS) {
      const value = upstream.headers.get(name);
      if (value) out.set(name, value);
    }
    out.set("Cache-Control", "no-store");
    return new Response(upstream.body, { status: upstream.status, headers: out });
  } catch (err) {
    const aborted = err instanceof Error && err.name === "AbortError";
    return Response.json(
      {
        detail: aborted
          ? "Backend did not respond in time."
          : "Backend is unreachable from the dashboard server.",
      },
      { status: aborted ? 504 : 502, headers: { "Cache-Control": "no-store" } },
    );
  } finally {
    clearTimeout(timer);
  }
}

async function handler(req: NextRequest): Promise<Response> {
  // Defence in depth: the URL parser already normalises away "..", but a path
  // that still contains one must never be forwarded.
  if (req.nextUrl.pathname.includes("..")) {
    return Response.json({ detail: "Invalid path." }, { status: 400 });
  }
  return forward(req);
}

export const GET = handler;
export const POST = handler;
export const PATCH = handler;
export const PUT = handler;
export const DELETE = handler;
