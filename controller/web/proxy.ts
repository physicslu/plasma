import { NextResponse, type NextRequest } from "next/server";
import { admitPublicDemoVisitor, PUBLIC_DEMO_SESSION_COOKIE, publicDemoSessionCookie } from "../../controller/bff/src/public-demo-session";

export function proxy(request: NextRequest): NextResponse {
  if (process.env.PLASMA_PUBLIC_MOCK_DEMO !== "1") return NextResponse.next();
  if (request.nextUrl.pathname === "/fleet") {
    return NextResponse.redirect(new URL("/fleet/mock", request.url), 307);
  }
  const admitted = admitPublicDemoVisitor(
    request.cookies.get(PUBLIC_DEMO_SESSION_COOKIE)?.value,
    request.method === "GET" || request.method === "HEAD",
  );
  if (!admitted.allowed) {
    return NextResponse.json({ ok: false, error: {
      code: "public_demo_busy", message: "The Mock Demo is in use or safely resetting. Retry later.",
    } }, { status: admitted.status ?? 423, headers: { "Cache-Control": "no-store" } });
  }
  const response = NextResponse.next();
  if (admitted.id) response.headers.set("Set-Cookie",
    publicDemoSessionCookie(admitted.id, request.nextUrl.protocol === "https:"));
  return response;
}

export const config = { matcher: ["/fleet", "/fleet/mock/:path*", "/api/:path*"] };
