import { issueManagerEventsSession, relayManagerEvents } from "../../../../../../controller/bff/src/manager-bff";

export async function GET(request: Request): Promise<Response> {
  return await relayManagerEvents(request);
}

export async function POST(request: Request): Promise<Response> {
  return issueManagerEventsSession(request);
}
