import { relayManagerMockFleetRequest } from "../../../../../../../controller/bff/src/manager-bff";

type Context = { params: Promise<{ action?: string[] }> };

async function relay(request: Request, context: Context): Promise<Response> {
  return relayManagerMockFleetRequest(request, ((await context.params).action ?? []).join("/"));
}

export { relay as GET, relay as POST };
