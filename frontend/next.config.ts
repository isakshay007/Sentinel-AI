import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // A self-contained server (.next/standalone) for the container image: no node_modules or npm at run time
  output: "standalone",
  poweredByHeader: false,
};

export default nextConfig;
