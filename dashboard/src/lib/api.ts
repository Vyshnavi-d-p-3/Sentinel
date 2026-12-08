// Typed fetch wrapper. Every call funnels through ``apiFetch`` so we can add
// auth headers, tracing, or retry policy in one place later.

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
    public readonly body: unknown = null,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

const JSON_HEADERS = { "Content-Type": "application/json" } as const;

// Backend calls go through the server-side proxy at /api/proxy, which attaches
// the API key from a server-only environment variable. The key must never be a
// NEXT_PUBLIC_* value: Next inlines those into the browser bundle, which would
// publish the key to every visitor.
const PROXY_PREFIX = "/api/proxy";

/** Route a backend path through the proxy; absolute URLs are left alone. */
export function proxied(path: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  return `${PROXY_PREFIX}${path.startsWith("/") ? path : `/${path}`}`;
}

const DEFAULT_FETCH_TIMEOUT_MS = 25_000;

export async function apiFetch<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const headers: Record<string, string> = {
    ...JSON_HEADERS,
    ...((init.headers as Record<string, string>) || {}),
  };
  // Abort hung requests so the UI does not spin forever when the API is down.
  let signal = init.signal;
  if (!signal && typeof AbortSignal !== "undefined" && "timeout" in AbortSignal) {
    signal = AbortSignal.timeout(DEFAULT_FETCH_TIMEOUT_MS);
  }

  // Relative paths go through the server-side proxy route, which injects the
  // API key. Absolute URLs bypass it.
  const resp = await fetch(proxied(path), {
    ...init,
    signal,
    headers,
    // The dashboard is read-only; never cache by default, each hook opts in.
    cache: init.cache ?? "no-store",
  });

  if (!resp.ok) {
    let body: unknown = null;
    try {
      body = await resp.json();
    } catch {
      /* non-JSON body; leave as null */
    }
    const detail =
      (body && typeof body === "object" && "detail" in (body as object)
        ? String((body as { detail: unknown }).detail)
        : null) || resp.statusText;
    throw new ApiError(
      `${resp.status} ${detail}`,
      resp.status,
      body,
    );
  }

  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

/** Build a querystring where undefined/null/empty values are dropped. */
export function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const out = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") continue;
    out.set(key, String(value));
  }
  const str = out.toString();
  return str ? `?${str}` : "";
}
