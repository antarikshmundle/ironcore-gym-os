import type { NextConfig } from "next";

/**
 * Where /api/* is proxied in production. The browser then talks only to the
 * frontend's own origin, so the HttpOnly session cookie is first-party
 * (SameSite=Lax keeps working, and browsers that block third-party cookies
 * do not break login) and no CORS preflight is needed.
 */
const API_ORIGIN = (process.env.IRONCORE_API_ORIGIN ?? "https://ironcore-gym-os.onrender.com").replace(/\/$/, "");

const nextConfig: NextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${API_ORIGIN}/:path*` }];
  },
};

export default nextConfig;
