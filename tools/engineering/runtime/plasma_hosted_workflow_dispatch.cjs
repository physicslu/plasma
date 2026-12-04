"use strict";

// Trusted hosted job only. A successful POST acknowledges admission, not build success.
const TARGETS = new Set(["ppu-bootstrap.yml", "z2-ps-release.yml", "control-station-runtime.yml",
  "windows-control-station-installer.yml", "macos-control-station-installer.yml"]);
async function dispatch({github, context, env, core}) {
  let request;
  try { request = JSON.parse(Buffer.from(env.DISPATCH_REQUEST, "base64").toString("utf8")); }
  catch (_) { return "DENIED"; }
  if (context.eventName !== "issue_comment" || context.actor !== "physicslu" ||
      context.repo.owner !== "physicslu" || context.repo.repo !== "plasma" ||
      env.GITHUB_RUN_ATTEMPT !== "1" || !/^[0-9a-f]{40}$/.test(env.DISPATCH_SHA || "") ||
      context.sha !== env.DISPATCH_SHA || !request || typeof request !== "object" ||
      Array.isArray(request) || Object.keys(request).sort().join(",") !== "inputs,ref,workflow" ||
      !TARGETS.has(request.workflow) || request.ref !== "main" || !request.inputs ||
      typeof request.inputs !== "object" || Array.isArray(request.inputs) ||
      Object.keys(request.inputs).length !== 0) return "DENIED";
  try {
    const branch = await github.rest.repos.getBranch({owner: "physicslu", repo: "plasma", branch: "main"});
    if (branch.data.commit.sha !== env.DISPATCH_SHA) return "DENIED";
  } catch (_) { return "DENIED"; } // No POST occurred.
  // main can move between the read and GitHub resolving this ref; API has no SHA precondition.
  try {
    const response = await github.rest.actions.createWorkflowDispatch({owner: "physicslu", repo: "plasma",
      workflow_id: request.workflow, ref: "main", inputs: request.inputs});
    if (response.status === 200 || response.status === 204) {
      const runId = response.data?.workflow_run_id;
      if (Number.isSafeInteger(runId) && runId > 0) core?.notice("WORKFLOW_DISPATCH_RUN_ID=" + runId);
      return "ACCEPTED";
    }
    return "UNKNOWN";
  } catch (error) {
    return Number.isInteger(error.status) && error.status >= 400 && error.status < 500 &&
      error.status !== 408 && error.status !== 429 ? "DENIED" : "UNKNOWN";
  }
}
module.exports = {dispatch};
