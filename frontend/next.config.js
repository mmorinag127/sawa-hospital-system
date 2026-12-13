/** @type {import('next').NextConfig} */
const nextConfig = {
  env: { SAWA_WORKER_IAM: process.env.SAWA_WORKER_IAM || "0" },
  output: "standalone",
  experimental: {
    proxyTimeout: 900000,
  },
  turbopack: {
    root: __dirname,
  },
  async headers() {
    const devEval = process.env.NODE_ENV !== "production" ? " 'unsafe-eval'" : "";
    return [
      { source: "/:path*", headers: [
        { key: "Strict-Transport-Security", value: "max-age=31536000; includeSubDomains" },
        { key: "X-Content-Type-Options", value: "nosniff" },
        { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
        { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
        { key: "X-Frame-Options", value: "SAMEORIGIN" },
        { key: "Content-Security-Policy", value: `default-src 'self'; base-uri 'self'; object-src 'none'; script-src 'self' 'unsafe-inline'${devEval} https://accounts.google.com/gsi/client; style-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/style; img-src 'self' data: blob:; font-src 'self' data:; frame-ancestors 'self'; frame-src 'self' blob: https://accounts.google.com; worker-src 'self' blob:; connect-src 'self' https://accounts.google.com/gsi/; form-action 'self' https://accounts.google.com` },
      ] },
      {
        source: "/((?!api|_next/static|_next/image|favicon.ico).*)",
        headers: [
          {
            key: "Cache-Control",
            value: "no-store, no-cache, must-revalidate, proxy-revalidate, max-age=0",
          },
          {
            key: "Pragma",
            value: "no-cache",
          },
          {
            key: "Expires",
            value: "0",
          },
          {
            key: "Cross-Origin-Opener-Policy",
            value: "same-origin-allow-popups",
          },
        ],
      },
    ];
  },
  async rewrites() {
    const target = process.env.API_PROXY_TARGET;
    const portalAuthTarget = process.env.PORTAL_AUTH_PROXY_TARGET || target;
    const shiftTarget = process.env.SHIFT_WEB_PROXY_TARGET;
    const schoolLunchTarget = process.env.SCHOOL_LUNCH_WEB_PROXY_TARGET;
    const routes = [
      { source: "/hospital", destination: "/hospital-dashboard" },
      { source: "/hospital/:path*", destination: "/:path*" },
    ];
    if (shiftTarget) {
      routes.push(
        { source: "/shift", destination: `${shiftTarget}/shift` },
        { source: "/shift-assets/:path*", destination: `${shiftTarget}/:path*` },
        { source: "/shift-manual/:path*", destination: `${shiftTarget}/manual/:path*` },
        { source: "/shift/api/:path*", destination: `${shiftTarget}/api/:path*` },
        { source: "/shift/:path*", destination: `${shiftTarget}/shift/:path*` },
      );
    }
    if (schoolLunchTarget) {
      routes.push(
        { source: "/school-lunch", destination: `${schoolLunchTarget}/school-lunch` },
        { source: "/school-lunch-assets/:path*", destination: `${schoolLunchTarget}/:path*` },
        { source: "/school-lunch/api/:path*", destination: `${schoolLunchTarget}/api/:path*` },
        { source: "/school-lunch/:path*", destination: `${schoolLunchTarget}/school-lunch/:path*` },
      );
    }
    if (portalAuthTarget && (portalAuthTarget !== target || process.env.SAWA_WORKER_IAM !== "1")) {
      routes.unshift(
        { source: "/api/portal/:path*", destination: `${portalAuthTarget}/portal/:path*` },
        { source: "/api/hospital/portal/:path*", destination: `${portalAuthTarget}/portal/:path*` },
      );
    }
    if (target && process.env.SAWA_WORKER_IAM !== "1") {
      routes.push(
        {
          source: "/api/hospital/:path*",
          destination: `${target}/:path*`,
        },
        {
          source: "/api/:path((?!assistant-trial(?:/|$)).*)",
          destination: `${target}/:path*`,
        },
      );
    }
    return {
      beforeFiles: routes,
      afterFiles: [],
      fallback: [],
    };
  },
};

module.exports = nextConfig;
