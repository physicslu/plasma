"use client";

import Link from "next/link";
import { useState } from "react";
import { useI18n } from "../i18n";
import "./demo.css";

export default function DemoLandingPage() {
  const { locale, t } = useI18n();
  const zh = locale === "zh-TW";
  const [videoOpen, setVideoOpen] = useState(false);

  return (
    <main className="demoLanding" data-route-marker="Choose a Demo">
      <section className="demoHero">
        <div className="demoBrand"><span>P</span><div><b>PLASMA</b><small>PROGRAMMING PLATFORM</small></div></div>
        <section className="demoOverview" aria-labelledby="demo-overview-title">
          <div className="demoOverviewHero">
            <div className="demoOverviewCopy">
              <p className="demoEyebrow">OPEN4TH LAB ｜ 開放原力實驗室</p>
              <h1 id="demo-overview-title">PLASMA</h1>
              <p className="demoOverviewSubtitle">Open Programming Platform · 開放燒錄平台</p>
              <p className="demoOverviewTagline">Open. Modular. Scalable.</p>
              <p>{zh
                ? "從家電、汽車到電腦，許多電子產品需要將程式寫入晶片才能運作。燒錄器負責完成這項工作。PLASMA 的目標，是讓燒錄設備與技術成為可持續演進的平台。"
                : "From appliances to cars and computers, many electronic products need software written into their chips. Dedicated IC programming equipment performs this task. PLASMA aims to make programming equipment and technology an extensible platform."}</p>
              <a className="demoOverviewLink" href="#product-modes">{zh ? "直接前往產品操作 ↓" : "Go to product modes ↓"}</a>
            </div>
            <div className="demoOverviewBrand" aria-hidden="true">
              <svg viewBox="0 0 480 220" focusable="false">
                <g fill="none" stroke="#a78bfa" strokeWidth="1.5" opacity=".65">
                  {[0, 1, 2, 3, 4, 5].map((i) => (
                    <g key={i}>
                      <path d={`M 12 ${45 + i * 26} H 104 L 148 ${67 + i * 17} H 164`} />
                      <path d={`M 316 ${67 + i * 17} H 332 L 376 ${45 + i * 26} H 468`} />
                    </g>
                  ))}
                </g>
                <rect x="164" y="38" width="152" height="144" rx="12" fill="#231d38" stroke="#b69afa" strokeWidth="2" />
                <rect x="171" y="45" width="138" height="130" rx="8" fill="none" stroke="#75629a" />
                <text x="240" y="104" textAnchor="middle" fill="#eef2fc" fontSize="25" fontWeight="700">PLASMA</text>
                <text x="240" y="137" textAnchor="middle" fill="#b69afa" fontSize="16" fontWeight="700" letterSpacing="5">OPP</text>
              </svg>
            </div>
          </div>

          <div className="demoOverviewSection demoOverviewPanel demoVideoPanel">
            <h2>PLASMA Technology Overview V2.1</h2>
            <p>{zh ? "認識傳統燒錄設備、OPP 與 OPF 的設計理念。播放影片時會連線至 YouTube。" : "Explore conventional IC programming equipment and the OPP and OPF design principles. Playing the video connects to YouTube."}</p>
            <div className="demoVideoFrame">
              {videoOpen ? (
                <iframe
                  src="https://www.youtube-nocookie.com/embed/SRXUREXNMAI?autoplay=1"
                  title="PLASMA Technology Overview V2.1"
                  allow="accelerometer; autoplay; encrypted-media; gyroscope; picture-in-picture; web-share"
                  referrerPolicy="strict-origin-when-cross-origin"
                  allowFullScreen
                />
              ) : (
                <button type="button" className="demoVideoPlay" onClick={() => setVideoOpen(true)}>
                  <span aria-hidden="true">▶</span>
                  {zh ? "播放技術介紹影片" : "Play technology overview"}
                </button>
              )}
            </div>
            <a className="demoOverviewLink" href="https://youtu.be/SRXUREXNMAI" target="_blank" rel="noopener noreferrer">{zh ? "在 YouTube 觀看 V2.1 ↗" : "Watch V2.1 on YouTube ↗"}</a>
          </div>

          <div className="demoOverviewSection">
            <h2>{zh ? "從專用產品走向開放平台" : "From dedicated products to an open platform"}</h2>
            <div className="demoOverviewGrid">
              <article className="demoOverviewPanel">
                <h3>{zh ? "傳統燒錄器" : "Conventional IC programming equipment"}</h3>
                <p>{zh
                  ? "常使用專用控制晶片與客製韌體，不一定需要完整作業系統。若晶片資料、燒錄方法與硬體高度耦合，新增晶片或更換硬體可能需要跨層修改與重複驗證。"
                  : "Often use dedicated controllers and custom embedded software without a full operating system. Where chip data, programming methods and hardware are tightly coupled, adding chips or changing hardware can require cross-layer changes and repeated validation."}</p>
              </article>
              <article className="demoOverviewPanel">
                <h3>PLASMA</h3>
                <p>{zh
                  ? "以 Embedded Linux、可重新配置的 FPGA 與共通介面為基礎，讓軟體、燒錄技術和硬體模組能獨立演進。仍需依實際晶片及硬體配置完成驗證。"
                  : "Uses embedded Linux, reconfigurable FPGA logic and common interfaces so software, programming technology and hardware modules can evolve independently. Each applicable chip and hardware configuration still needs validation."}</p>
              </article>
            </div>
          </div>

          <div className="demoOverviewSection demoOverviewGrid">
            <article className="demoOverviewPanel demoOpp">
              <h2>OPP</h2>
              <h3>Open Programming Platform · 開放式燒錄平台</h3>
              <p>{zh
                ? "以標準化介面、可程式化引擎與模組化硬體為設計方向。主控與 Engine、轉接板等元件可依契約擴充；目前實體參考原型以 PYNQ-Z2 為基礎。"
                : "A platform direction based on standard interfaces, programmable engines and modular hardware. Hosts, engines and adapter boards can evolve against defined contracts; the current physical reference prototype uses PYNQ-Z2."}</p>
            </article>
            <article className="demoOverviewPanel demoOpf">
              <h2>OPF</h2>
              <h3>Open Programming Framework · 開放式燒錄框架</h3>
              <p>{zh
                ? "以共通的操作、能力與結果契約整合不同燒錄技術，降低重複開發。OpenOCD 為目前主要參考引擎；原廠及自主技術是可擴充方向，並非全部已完成整合或驗證。"
                : "Common operation, capability and result contracts support reuse of programming technology. OpenOCD is the current primary reference engine; vendor and in-house technologies are extension directions, not all integrated or qualified."}</p>
            </article>
          </div>

          <div className="demoOverviewSection">
            <h2>{zh ? "系統架構" : "System architecture"}</h2>
            <ol className="demoArchitecture">
              <li><b>Host</b><span>{zh ? "上位機：任務與生產管理" : "Job and production management"}</span></li>
              <li><b>Embedded Linux / PS</b><span>{zh ? "燒錄運算、執行管理與安全控制" : "Programming execution, runtime management and safety"}</span></li>
              <li><b>FPGA / PL</b><span>{zh ? "精確硬體協定時序與訊號控制" : "Precise hardware protocol timing and signal control"}</span></li>
            </ol>
          </div>

          <div className="demoOverviewSection demoOverviewPanel">
            <h2>{zh ? "工程成果與驗證邊界" : "Engineering evidence and qualification"}</h2>
            <p>{zh
              ? "已建立雙 Site SWD 實體原型及歷史實機燒錄證據。多 Site／多 PPU 的擴充方向不代表已完成量產硬體驗證。晶片資料庫採分級資格管理，L2 為軟體適用性證據，L3 為指定實體配置的驗證證據；實際燒錄仍需通過獨立的執行安全條件。"
              : "A two-site SWD physical prototype and historical programming evidence have been established. Multi-site and multi-PPU expansion does not establish production hardware qualification. Catalog L2 denotes software applicability evidence and L3 evidence for a specified physical configuration; real programming remains subject to independent execution safety checks."}</p>
            <a className="demoOverviewLink" href="https://open4th.com/">{zh ? "品牌官網：open4th.com" : "Brand website: open4th.com"}</a>
          </div>
        </section>

        <p className="demoEyebrow" id="product-modes">{t("demo.eyebrow")}</p>
        <h2 className="demoModesTitle">{t("demo.title")}</h2>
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
