"use client";

import { useState } from "react";
import FactoryConsoleV2 from "../factory-console-v2";
import MockRuntimeSettingsPanel from "../../engineering/mock-runtime-settings";
import type { MockRuntimeSettings } from "../../mock-runtime-api";
import MockFleetControl, { type MockFleetState } from "./mock-fleet-control";

export default function Page() {
  const [settings, setSettings] = useState<MockRuntimeSettings | null>(null);
  const [fleet, setFleet] = useState<MockFleetState | null>(null);
  // An unknown or unsupported state keeps the panel, which reports for itself:
  // a development Mock is started outside this Control Station.
  const live = fleet === null || fleet === "running" || fleet === "unsupported";
  return <>
    <div style={{ margin: "10px 12px 0" }}><MockFleetControl onState={setFleet} /></div>
    <FactoryConsoleV2 mockOnly mockSettings={live ? settings : null} />
    {live && <MockRuntimeSettingsPanel onAppliedSettings={setSettings} />}
  </>;
}
