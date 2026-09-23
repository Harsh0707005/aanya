import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  output: "export",
  // Directory indexes (signup/index.html) so Caddy and plain file servers
  // resolve /signup without relying on extension rewriting.
  trailingSlash: true,
};

export default nextConfig;
