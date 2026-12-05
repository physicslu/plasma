import { relayManagerCatalogManagementRequest } from "../../../../../../../controller/bff/src/manager-bff";

export const GET = (request: Request) => relayManagerCatalogManagementRequest(request, "");
