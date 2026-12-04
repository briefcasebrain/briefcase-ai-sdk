import { defineConfig } from "vitest/config";

// The package's own tests. Examples have their own configuration and need services this run does not start.
export default defineConfig({ test: { include: ["test/**/*.test.ts"] } });
