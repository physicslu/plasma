"use strict";

// Trusted, GitHub-hosted observation only. No SWPC or candidate execution.
const ISSUE = 981;
const SHA = /^[a-f0-9]{40}$/;
const ID = /^[1-9][0-9]{0,19}$/;
const BOT = "github-actions[bot]";
const PATHS = {
  "path2-cli": "development-execute",
  "path3-codex": "development-codex",
};
const FINAL = {
  success: "COMPLETED", failure: "FAILED", cancelled: "CANCELLED", skipped: "NOT_RUN",
};

async function track({github, context, core, env}) {
  const {payload, repo, eventName, actor, sha, runId, runNumber} = context;
  const comment = payload.comment || {};
  const issue = payload.issue || {};
  const orderId = String(comment.id);
  const run = String(runId);
  const attempt = String(env.GITHUB_RUN_ATTEMPT);
  const number = String(runNumber);
  const path = env.TRACK_PATH;
  const phase = env.TRACK_PHASE;
  const hosted = path === "path2-cli" && env.TRACK_CAPABILITY === "workflow-dispatch";
  if (repo.owner !== "physicslu" || repo.repo !== "plasma" ||
      eventName !== "issue_comment" || actor !== "physicslu" ||
      payload.action !== "created" || issue.number !== ISSUE || issue.pull_request ||
      comment.user?.login !== "physicslu" || payload.sender?.login !== "physicslu" ||
      !ID.test(orderId) || orderId !== env.TRACK_ORDER_ID ||
      !ID.test(run) || !ID.test(attempt) || !ID.test(number) ||
      !SHA.test(sha) || env.TRACK_TRUSTED_SHA !== sha ||
      !SHA.test(env.TRACK_PINNED_SHA || "") ||
      !Object.hasOwn(PATHS, path) ||
      !["AUTHORIZED", "FINAL"].includes(phase) ||
      typeof comment.created_at !== "string" ||
      !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(comment.created_at)) {
    throw new Error("TRACKING_IDENTITY_DENIED");
  }
  const result = phase === "FINAL" ?
    (hosted ? env.TRACK_HOSTED_RESULT :
      path === "path2-cli" ? env.TRACK_PATH2_RESULT : env.TRACK_PATH3_RESULT) : null;
  if (phase === "FINAL" && !Object.hasOwn(FINAL, result)) {
    throw new Error("TRACKING_RESULT_DENIED");
  }
  const status = phase === "FINAL" ? FINAL[result] : "AUTHORIZED";
  const marker = "<!-- plasma-run-tracking.v1:" + orderId + ":" + run + ":" + attempt + " -->";
  const url = "https://github.com/physicslu/plasma/actions/runs/" + run;
  const data = {
    schema: "plasma.dispatch.run-tracking.v1",
    work_order_comment_id: orderId,
    run_id: run,
    run_number: number,
    run_attempt: attempt,
    trusted_sha: sha,
    source_sha: env.TRACK_PINNED_SHA,
    execution_path: path,
    execution_job: hosted ? "development-hosted-dispatch" : PATHS[path],
    status,
    execution_job_result: result,
    run_url: url,
    evidence: "WORKFLOW_JOB_STATUS_ONLY",
  };
  const body = [
    marker,
    "**PLASMA Run Tracking — " + status + "**",
    "Work Order #" + orderId + " · " + path + " · [Run #" + number + "](" + url + ") · Attempt " + attempt,
    "Source: `" + data.source_sha + "`",
    "Execution job status only; inspect Jobs / Artifacts for actual acceptance.",
    "```json", JSON.stringify(data, null, 2), "```",
  ].join("\n");
  const args = {owner: repo.owner, repo: repo.repo};
  // A tracker can only have been created after this authenticated order.
  // Paginate to avoid missing a record when multiple Work Orders are active.
  const comments = await github.paginate(github.rest.issues.listComments, {
    ...args, issue_number: ISSUE, since: comment.created_at, per_page: 100,
  });
  const matches = comments.filter(c => c.user?.login === BOT &&
    c.user?.type === "Bot" && typeof c.body === "string" &&
    c.body.startsWith(marker + "\n"));
  if (matches.length > 1) throw new Error("TRACKING_DUPLICATE_DENIED");
  if (matches.length === 1) {
    if (!ID.test(String(matches[0].id)) || String(matches[0].id) === orderId) {
      throw new Error("TRACKING_COMMENT_DENIED");
    }
    // Registration is idempotent and never downgrades a finalized record.
    if (phase === "FINAL") {
      await github.rest.issues.updateComment({...args, comment_id: matches[0].id, body});
    }
  } else {
    // Also permits finalization on a failed-jobs-only rerun whose registration
    // job was not rerun. Never retry an ambiguous create within this invocation.
    await github.rest.issues.createComment({...args, issue_number: ISSUE, body});
  }
  core.info("PLASMA_RUN_TRACKING_" + status);
}

module.exports = {track};
