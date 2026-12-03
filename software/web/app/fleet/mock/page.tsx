import FactoryConsoleV2 from "../factory-console-v2";
import MockRuntimeSettingsPanel from "../../engineering/mock-runtime-settings";

export default function Page() {
  return <>
    <FactoryConsoleV2 mockOnly />
    <MockRuntimeSettingsPanel />
  </>;
}
