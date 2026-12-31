"use client";

import { useEffect, useState, useSyncExternalStore } from "react";
import { getBatchExecutionActivityCount, subscribeBatchExecutionActivity } from "./batch-execution-activity";
import { useI18n } from "./i18n";
import { modeSwitchLocked } from "./product-mode";

const SHOW_AFTER_MS = 150;
const STILL_WAITING_AFTER_MS = 10_000;

type Pending = { target: string; from: string };

function currentPage(): string {
  return window.location.pathname + window.location.search;
}

/** The page of this Console that a click opens in this tab, else null. */
function clickedPage(event: MouseEvent): string | null {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return null;
  const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
  if (!link || link.getAttribute("aria-disabled") === "true" || link.hasAttribute("download")) return null;
  if (link.target && link.target !== "_self") return null;
  const url = new URL(link.href, window.location.href);
  if (url.origin !== window.location.origin || url.pathname + url.search === currentPage()) return null;
  return url.pathname + url.search + url.hash;
}

/**
 * Tells that a followed link has not opened its page yet (#1526). It only
 * watches: no request is started, ended or repeated here. A page that waits is
 * never called failed; the operator may ask for it again.
 */
export function NavigationFeedback() {
  const { t } = useI18n();
  const [pending, setPending] = useState<Pending | null>(null);
  const [stage, setStage] = useState<"quiet" | "opening" | "waiting">("quiet");
  const executionCount = useSyncExternalStore(
    subscribeBatchExecutionActivity, getBatchExecutionActivityCount, () => 0);

  useEffect(() => {
    function start(target: string | null) {
      if (!target) return;
      setStage("quiet");
      setPending({ target, from: currentPage() });
    }
    const clicked = (event: MouseEvent) => start(clickedPage(event));
    const ended = () => setPending(null);
    // On window: a locked link stops its click before it comes here.
    window.addEventListener("click", clicked);
    window.addEventListener("popstate", ended);
    window.addEventListener("pageshow", ended);
    return () => {
      window.removeEventListener("click", clicked);
      window.removeEventListener("popstate", ended);
      window.removeEventListener("pageshow", ended);
    };
  }, []);

  useEffect(() => {
    if (!pending) return;
    const opening = window.setTimeout(() => setStage("opening"), SHOW_AFTER_MS);
    const waiting = window.setTimeout(() => setStage("waiting"), STILL_WAITING_AFTER_MS);
    // The router changes the address together with the new page.
    const watch = window.setInterval(() => {
      if (currentPage() !== pending.from) setPending(null);
    }, 50);
    return () => {
      window.clearTimeout(opening);
      window.clearTimeout(waiting);
      window.clearInterval(watch);
    };
  }, [pending]);

  const shown = pending !== null && stage !== "quiet";
  const locked = pending !== null
    && modeSwitchLocked(window.location.pathname, pending.target, executionCount);

  function openAgain() {
    if (!pending || modeSwitchLocked(window.location.pathname, pending.target,
      getBatchExecutionActivityCount())) return;
    setStage("opening");
    setPending({ ...pending });
    window.location.assign(pending.target);
  }

  return (
    <div className={shown ? "navigationFeedback shown" : "navigationFeedback"}>
      {/* No role: it is on every page, where a page's own status is asked for by role. */}
      <span aria-live="polite">
        {shown && t(stage === "waiting" ? "nav.stillWaiting" : "nav.opening")}
      </span>
      {shown && stage === "waiting" && !locked && (
        <button type="button" onClick={openAgain}>{t("nav.reload")}</button>
      )}
    </div>
  );
}
