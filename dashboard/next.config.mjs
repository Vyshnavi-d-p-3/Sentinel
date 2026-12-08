/** @type {import('next').NextConfig} */
// Standalone bundle is only emitted when STANDALONE_BUILD=1 (Dockerfile sets it).
// Omitting it locally avoids flaky dev watchers / `.next` issues on macOS (EMFILE).
const standalone =
  process.env.STANDALONE_BUILD === "1" || process.env.DOCKER_BUILD === "1";

const nextConfig = {
  reactStrictMode: true,
  ...(standalone ? { output: "standalone" } : {}),
  poweredByHeader: false,
  // Keep the path exactly as sent so /api/proxy/api/v1/config/ reaches the
  // backend with its trailing slash instead of being redirected without one.
  skipTrailingSlashRedirect: true,
  // No rewrites: backend calls go through the server-side route handler at
  // src/app/api/proxy/[...path]/route.ts. A rewrite cannot attach a secret, and
  // the old `/health` rewrite was shadowed by the `/health` page anyway, so that
  // request was answered with HTML instead of JSON.
  // Hardening: deny clickjacking, MIME-type sniffing, etc. These complement
  // the FastAPI backend's security headers — both layers ship them so an
  // operator can serve the dashboard from a separate CDN if they want.
  async headers() {
    const securityHeaders = [
      { key: "X-Content-Type-Options", value: "nosniff" },
      { key: "X-Frame-Options", value: "DENY" },
      { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
      { key: "Permissions-Policy", value: "geolocation=(), microphone=(), camera=()" },
    ];
    return [{ source: "/(.*)", headers: securityHeaders }];
  },
};

export default nextConfig;
