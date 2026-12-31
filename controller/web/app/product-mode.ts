export type ProductMode = "production" | "engineering";

export const PRODUCT_MODE_ROUTES: Record<ProductMode, string> = {
  production: "/fleet",
  engineering: "/engineering",
};

export function productModeForPath(pathname: string): ProductMode | null {
  if (pathname === "/fleet" || pathname.startsWith("/fleet/")) return "production";
  if (pathname === "/engineering" || pathname.startsWith("/engineering/")) return "engineering";
  return null;
}

/** While a Batch runs, its Product Mode may not be left. */
export function modeSwitchLocked(fromPath: string, toPath: string, executionCount: number): boolean {
  const mode = productModeForPath(fromPath);
  return mode !== null && executionCount > 0 && productModeForPath(toPath.split(/[?#]/)[0]) !== mode;
}
