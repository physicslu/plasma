import {test,expect} from '@playwright/test';
test('64 sites, independent visitor, no backend requests and local E/P/V',async({browser,page})=>{
 const calls:string[]=[];page.on('request',r=>{if(!r.url().startsWith('http://127.0.0.1:4173/')||new URL(r.url()).pathname.startsWith('/api/'))calls.push(r.url())});
 await page.goto('/');await expect(page.locator('[data-production-site]')).toHaveCount(64);
 const other=await browser.newPage();await other.goto('/');
 await page.getByRole('button',{name:'START',exact:false}).first().click();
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
test('abort and reset',async({page})=>{await page.goto('/');await page.getByLabel('Repeat Count').fill('10');await page.getByRole('button',{name:'START',exact:false}).first().click();await page.getByTestId('confirm-programming-start').click();await page.getByRole('button',{name:'ABORT'}).click();await expect(page.locator('[data-site-state="cancelled"]')).toHaveCount(64);await page.getByRole('button',{name:'RESET DEMO'}).click();await expect(page.locator('[data-site-state="ready"]')).toHaveCount(64)});
