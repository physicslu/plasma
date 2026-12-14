import {test,expect} from '@playwright/test';
test('64 sites, independent visitor, no backend requests and local E/P/V',async({browser,page})=>{
 const calls:string[]=[];page.on('request',r=>{if(!r.url().startsWith('http://127.0.0.1:4173/')||new URL(r.url()).pathname.startsWith('/api/'))calls.push(r.url())});
 await page.goto('/');await expect(page.locator('[data-production-site]')).toHaveCount(64);
 const other=await browser.newPage();await other.goto('/');
 await page.locator('[data-programming-job-action="start"]').click();
 await page.getByTestId('confirm-programming-start').click();
 await expect(page.locator('[data-site-state="success"]')).toHaveCount(64);
 await expect(other.locator('[data-site-state="ready"]')).toHaveCount(64);
 expect(calls).toEqual([]);await other.close();
});
test('original IC picker searches full verified catalog and L1 cannot start',async({page,request})=>{
 const manifest=await (await request.get('/catalog/manifest.json')).json();
 let l1:any,l2:any;
 for(const shard of manifest.shards){const rows=await (await request.get('/catalog/'+shard.file)).json();l1??=rows.find((r:any)=>r.qualification_level===1);l2??=rows.find((r:any)=>r.qualification_level>=2)}
 expect(l1).toBeTruthy();expect(l2).toBeTruthy();
 await page.goto('/');
 const input=page.getByLabel('Target IC',{exact:true});
 const select=async(row:any)=>{await input.fill(row.icpn);const item=page.getByRole('listbox',{name:'Target IC search results'}).getByRole('option').filter({hasText:row.icpn}).filter({hasText:row.vendor}).first();await expect(item).toBeVisible({timeout:15000});await expect(item).toContainText('L'+row.qualification_level+' ·');await item.click()};
 await select(l1);await expect(page.locator('[data-programming-job-action="start"]')).toBeDisabled();
 await select(l2);await expect(page.locator('[data-programming-job-action="start"]')).toBeEnabled();
});
test('abort and reset',async({page})=>{await page.goto('/');await page.getByLabel('Repeat Count').fill('10');await page.locator('[data-programming-job-action="start"]').click();await page.getByTestId('confirm-programming-start').click();await page.locator('[data-programming-job-action="abort"]').click();await expect(page.locator('[data-site-state="cancelled"]')).toHaveCount(64);await page.getByRole('button',{name:'重設展示',exact:true}).click();await expect(page.locator('[data-site-state="ready"]')).toHaveCount(64)});

test('manual repeat requires per-site replacement; other sites remain waiting',async({page})=>{
 await page.goto('/');await page.getByLabel('Repeat Count').fill('2');
 await page.locator('[data-programming-job-action="start"]').click();await page.getByTestId('confirm-programming-start').click();
 await expect(page.locator('[data-site-state="waiting"]')).toHaveCount(64);
 await expect(page.locator('[data-programming-job-action="start"]')).toBeDisabled();
 await page.getByLabel('PPU 1 Site 1 IC replaced',{exact:true}).check();
 await page.locator('[data-programming-job-action="start"]').click();
 await expect(page.locator('[data-production-ppu="1"] [data-production-site="1"]')).toHaveAttribute('data-site-state','success');
 await expect(page.locator('[data-site-state="waiting"]')).toHaveCount(63);
 await page.locator('[data-programming-job-action="abort"]').click();
 await expect(page.locator('[data-site-state="cancelled"]')).toHaveCount(63);
});
test('product Mock Settings applies deterministic fault injection; log history local',async({page})=>{
 await page.goto('/');await page.getByLabel('Program error rate percent').fill('100');
 await page.getByRole('button',{name:'Apply Settings',exact:true}).click();
 await expect(page.locator('.settingsRevisionBadge')).toContainText('REV 2');
 await page.getByLabel('Site Retry Limit').fill('1');
 await page.locator('[data-programming-job-action="start"]').click();await page.getByTestId('confirm-programming-start').click();
 await expect(page.locator('[data-site-state="faulted"]')).toHaveCount(64);
 await expect(page.getByLabel('Production batch log')).toContainText('FAIL 64');
 await page.getByRole('button',{name:'歷史',exact:true}).click();
 await page.getByRole('button',{name:'載入歷史',exact:true}).click();
 await expect(page.getByLabel('Production batch log')).toContainText('FAIL 64');
});
test('original theme and responsive layout',async({page},info)=>{
 await page.goto('/');await page.getByRole('button',{name:'Dark',exact:true}).click();
 await expect(page.locator('html')).toHaveAttribute('data-theme','dark');
 await page.getByRole('button',{name:'Light',exact:true}).click();
 await page.screenshot({path:info.outputPath('uidemo-desktop.png'),fullPage:true});
 await page.setViewportSize({width:390,height:844});
 await expect(page.locator('[data-production-site]')).toHaveCount(64);
 await page.screenshot({path:info.outputPath('uidemo-mobile.png'),fullPage:true});
});

for(const width of [1440,390]){
 test('Profile alignment and localized operator controls at '+width+'px',async({page},info)=>{
  await page.setViewportSize({width,height:900});
  await page.goto('/');
  const field=page.locator('[data-programming-job-field="target"]');
  const profile=field.locator('[data-programming-job-profile]');
  const picker=field.locator('.icPicker');
  const label=field.locator(':scope > strong');
  for(const zh of [true,false]){
   await page.getByRole('button',{name:zh?'繁中':'EN',exact:true}).click();
   await expect(page.locator('html')).toHaveAttribute('lang',zh?'zh-TW':'en-US');
   await expect(profile).toHaveText(zh?'燒錄 Profile · 僅供展示 · NO_RESET（模擬）':'Programming Profile · Demo only · NO_RESET (simulated)');
   await expect(picker.locator('input')).toHaveAttribute('placeholder',zh?'預設模擬目標（可另選料號）':'Synthetic demo target (optional override)');
   await expect(page.locator('[data-programming-job-action="start"]')).toHaveText(zh?'▶ 開始燒錄':'▶ START PROGRAMMING');
   await expect(page.locator('[data-programming-job-action="abort"]')).toHaveText(zh?'■ 中止':'■ ABORT');
   const p=(await profile.boundingBox())!,i=(await picker.boundingBox())!,l=(await label.boundingBox())!,f=(await field.boundingBox())!;
   expect(Math.abs(p.x-i.x)).toBeLessThanOrEqual(2);
   expect(p.y).toBeGreaterThanOrEqual(i.y+i.height-1);
   expect(p.x+p.width).toBeLessThanOrEqual(f.x+f.width+1);
   expect(await profile.evaluate(el=>el.scrollWidth<=el.clientWidth+1)).toBe(true);
   if(width>760)expect(i.x).toBeGreaterThanOrEqual(l.x+l.width-1);
   else expect(Math.abs(l.x-i.x)).toBeLessThanOrEqual(2);
   await field.screenshot({path:info.outputPath('profile-'+width+'-'+(zh?'zh':'en')+'.png')});
  }
 });
}
