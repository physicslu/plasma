"use client";

import Link from "next/link";
import { useI18n } from "../i18n";
import "./demo.css";

export default function DemoLandingPage() {
  const { locale, t } = useI18n();
  const zh = locale === "zh-TW";

  return (
    <main className="demoLanding" data-route-marker="Choose a Demo">
      <section className="demoHero">
        <div className="demoBrand"><span>P</span><div><b>PLASMA</b><small>PROGRAMMING PLATFORM</small></div></div>
        <p className="demoEyebrow">{t("demo.eyebrow")}</p>
        <h1>{t("demo.title")}</h1>
        <p className="demoLead">{t("demo.lead")}</p>

        <div className="demoChoices">
          <Link
            className="demoCard fleet"
            href="/fleet"
          >
            <div className="demoCardHead"><span>01</span><b>{t("mode.production")}</b></div>
            <h2>{t("demo.production.title")}</h2>
            <p>{t("demo.production.description")}</p>
            <strong>{t("demo.production.open")}</strong>
          </Link>

          <Link
            className="demoCard"
            href="/engineering"
          >
            <div className="demoCardHead"><span>02</span><b>{t("mode.engineering")}</b></div>
            <h2>{t("demo.engineering.title")}</h2>
            <p>{t("demo.engineering.description")}</p>
            <strong>{t("demo.engineering.open")}</strong>
          </Link>

          <Link
            className="demoCard utility"
            href="/devices"
          >
            <div className="demoCardHead"><span>03</span><b>{zh ? "料號查詢" : "IC LOOKUP"}</b></div>
            <h2>IC Selector</h2>
            <p>
              {zh
                ? "直接輸入 ICPN／IC identifier 查詢 Vendor、Family、OCD mapping 與目前可用的驗證證據。"
                : "Search an ICPN or IC identifier directly for Vendor, Family, OCD mapping, and currently available validation evidence."}
            </p>
            <strong>{zh ? "查詢 IC 料號 →" : "Open IC Selector →"}</strong>
          </Link>

          <Link className="demoCard documents" href="/documents">
            <div className="demoCardHead"><span>04</span><b>{zh ? "操作文件" : "DOCUMENTS"}</b></div>
            <h2>{zh ? "文件" : "Documents"}</h2>
            <p>
              {zh
                ? "查看 PMode / EMode 操作流程、Programming Job、Batch / Status、Gateway 與 Mock 設定說明。"
                : "Read PMode / EMode operation flows and references for Programming Job, Batch / Status, Gateway, and Mock settings."}
            </p>
            <strong>{zh ? "開啟操作文件 →" : "Open Documents →"}</strong>
          </Link>

          <Link className="demoCard utility" href="/ic-management">
            <div className="demoCardHead"><span>05</span><b>{zh ? "料號管理" : "IC CATALOG"}</b></div>
            <h2>IC Management</h2>
            <p>{zh ? "管理本地料號與官方 Catalog 候選版本、來源證據及修訂紀錄。" : "Manage local ICs, official Catalog candidates, source evidence, and revision history."}</p>
            <strong>{zh ? "開啟 IC Management →" : "Open IC Management →"}</strong>
          </Link>

          <Link className="demoCard fleet mock" href="/fleet/mock">
            <div className="demoCardHead"><span>06</span><b>MOCK RESULT · {t("demo.mock.simulated")}</b></div>
            <h2>PMode Mock</h2>
            <p>{zh ? "獨立的模擬量產操作入口。透過正式 Manager 與 Mock PPU 執行；結果不代表實體燒錄驗證。" : "Standalone simulated factory flow through the Manager and Mock PPU. Results are not physical programming qualification."}</p>
            <strong>{zh ? "開啟 Mock PMode →" : "Open Mock PMode →"}</strong>
          </Link>
        </div>

        <div className="demoBoundary">
          <b>{t("demo.boundary.title")}</b>
          <span>{t("demo.boundary.description")}</span>
        </div>
      </section>
    </main>
  );
}
