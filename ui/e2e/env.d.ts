// Minimal ambient declaration for the Node `process.env` access used by the
// Playwright specs, so they type-check without adding @types/node to the pinned
// dependency set. Playwright's runner supplies the real `process` at run time.
declare const process: {
  env: Record<string, string | undefined>
}
