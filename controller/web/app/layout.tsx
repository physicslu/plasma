import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import "./globals.css";
import "./details.css";
import "./global-nav.css";
import { GlobalNav } from "./global-nav";
import { I18nProvider } from "./i18n";
import { NavigationFeedback } from "./navigation-feedback";
import { GatewayTransportProvider } from "./gateway-transport-provider";
import { WorkspaceSessionProvider } from "./workspace-session";

const sans = Geist({ variable: "--font-sans", subsets: ["latin"] });
const mono = Geist_Mono({ variable: "--font-mono", subsets: ["latin"] });
const apiBaseStorageMigration = `
(() => {
  try {
    const versionKey = "plasma-api-base-version";
    const migrationComplete = window.localStorage.getItem(versionKey) === "3";
    const apiKey = "plasma-api-base";
    if (!migrationComplete) {
      // Schema v3 retires Browser-owned direct Gateway endpoints. Clear any
      // previously stored absolute endpoint; runtime routing resolves to the
      // same-origin Manager-owned transport.
      window.localStorage.removeItem(apiKey);
      window.localStorage.setItem(versionKey, "3");
    }
    // The Control Station is Manager-managed only: the retired standalone
    // API mode and the standalone PPU-local Batch reconnect handles are stale.
    window.localStorage.removeItem("plasma-api-mode");
    window.sessionStorage.removeItem("plasma-production-active-batch-v1");
    window.sessionStorage.removeItem("plasma-engineering-active-batch-v1");
  } catch {
    // Storage is optional; runtime routing remains authoritative.
  }
})();
`;

export const metadata: Metadata = {
  title: "Plasma Control Station",
  description: "Multi-site IC programming Control Station",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="zh-Hant">
      <head>
        <script dangerouslySetInnerHTML={{ __html: apiBaseStorageMigration }} />
      </head>
      <body className={`${sans.variable} ${mono.variable}`}>
        <I18nProvider>
          <WorkspaceSessionProvider>
            <GatewayTransportProvider>
              <GlobalNav />
              <NavigationFeedback />
              {children}
            </GatewayTransportProvider>
          </WorkspaceSessionProvider>
        </I18nProvider>
      </body>
    </html>
  );
}
