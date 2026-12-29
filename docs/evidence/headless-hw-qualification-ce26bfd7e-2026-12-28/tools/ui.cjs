// ui.cjs : one real two-Site Batch started by hand-like clicks in the installed Web UI (Chromium on the SWPC, loopback Console), then a read-only look at the PPU page.
const {createRequire}=require("module"); const req=createRequire("<plasma>/repo/controller/web/e2e/package.json"); const {chromium}=req("@playwright/test");
const [N,BD]=process.argv.slice(2), U="http://127.0.0.1:18190"; const fs=require("fs");
(async()=>{ const b=await chromium.launch(); const out={errors:[],writes:[]};
 try{ const p=await b.newPage({viewport:{width:1500,height:1300}}); await p.addInitScript(()=>localStorage.setItem("plasma-locale","en-US"));
  p.on("pageerror",e=>out.errors.push(String(e))); p.on("request",r=>{ if(r.method()!=="GET") out.writes.push(r.method()+" "+new URL(r.url()).pathname); });
  p.on("response",async r=>{ if(r.request().method()==="POST"&&r.url().endsWith("/programming/batches")){ out.batch_http=r.status(); try{ out.batch_id=(await r.json()).batch.batch_id }catch(e){ out.errors.push(String(e)) } } });
  await p.goto(U+"/engineering"); await p.getByRole("button",{name:/Programming|燒錄/}).first().click();
  const w=p.locator('[data-programming-backend="manager"]'); await w.getByTestId("managed-backend").filter({hasText:"ONLINE"}).waitFor({timeout:30000});
  const j=p.getByRole("region",{name:"Engineering Programming Job"}); await j.getByPlaceholder("Search ICPN / IC identifier...").fill("STM32F103C8T6"); await j.getByRole("option",{name:/STM32F103C8T6/}).first().click();
  for(const s of [1,2]) await w.getByLabel(`Select SITE ${s} for programming`).check();
  if(process.argv[5]==="bundle"){ await j.getByRole("radio",{name:"Bundle",exact:true}).click(); await j.getByLabel("Engineering Programming Bundle file").setInputFiles(BD+"/bsw01-D.zip"); } else await j.getByLabel("Engineering Programming Image file").setInputFiles(N+"/p5/fw-D.bin");
  const st=j.getByRole("button",{name:/START PROGRAMMING/}); for(let i=0;i<60&&!(await st.isEnabled());i++) await p.waitForTimeout(500);
  await p.screenshot({path:N+"/p5/ui-1-before-start.png"}); if(process.argv[4]!=="go"){ out.start_enabled=await st.isEnabled(); return; }
  await st.click(); const c=p.getByTestId("confirm-programming-start"); await c.waitFor(); await p.screenshot({path:N+"/p5/ui-2-confirm.png"}); await c.click();
  for(let i=0;i<60&&!out.batch_http;i++) await p.waitForTimeout(500);
  for(let i=0;out.batch_id&&i<180;i++){ const s=await (await p.request.get(U+"/api/manager/programming/batches/"+out.batch_id)).json(); if(s.batch&&s.batch.finished_at){ out.outcome=s.batch.outcome; break } await p.waitForTimeout(500) }
  await p.waitForTimeout(3000); await p.screenshot({path:N+"/p5/ui-3-finished.png"}); fs.writeFileSync(N+"/p5/ui-text.txt",await p.locator("body").innerText());
  const n=out.writes.length; for(const [l,f] of [["en-US","ui-4-ppu-page.png"],["zh-TW","ui-5-ppu-page-zh.png"]]){ const q=await b.newPage({viewport:{width:1500,height:1500}}); await q.addInitScript(x=>localStorage.setItem("plasma-locale",x),l); q.on("pageerror",e=>out.errors.push(String(e))); q.on("request",r=>{ if(r.method()!=="GET") out.writes.push("PPU page "+r.method()+" "+new URL(r.url()).pathname) }); await q.goto(U+"/engineering"); await q.locator(".engineeringSidebar nav").getByRole("button",{name:"PPU",exact:true}).click(); await q.waitForTimeout(6000); await q.screenshot({path:N+"/p5/"+f,fullPage:true}); await q.close(); }
  out.writes_on_ppu_page=out.writes.length-n;
 }catch(e){ out.errors.push(String(e)) } finally{ await b.close(); console.log(JSON.stringify(out,null,1)); }
})();
