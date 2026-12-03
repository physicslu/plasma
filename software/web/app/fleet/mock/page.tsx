"use client";

import { useState } from "react";
import FactoryConsoleV2 from "../factory-console-v2";
import MockRuntimeSettingsPanel from "../../engineering/mock-runtime-settings";
import type { MockRuntimeSettings } from "../../mock-runtime-api";

export default function Page() {
  const [settings, setSettings] = useState<MockRuntimeSettings | null>(null);
  return <>
    <FactoryConsoleV2 mockOnly mockSettings={settings} />
    <MockRuntimeSettingsPanel mockFleet onAppliedSettings={setSettings} />
  </>;
}
