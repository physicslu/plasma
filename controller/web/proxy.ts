import { machineHostGuard } from "../bff/src/machine-bff";

/** Runs before every page and API route. */
export function proxy(request: Request): Response | undefined {
  return machineHostGuard(request);
}
