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
test('catalog comes from verified static shards; no L0',async({page})=>{
 await page.goto('/');const vendors=page.getByLabel('Manufacturer');await expect(vendors.locator('option')).not.toHaveCount(1);await vendors.selectOption({index:1});
 await expect(page.getByRole('listbox').getByRole('option').first()).toBeVisible();
 await expect(page.getByRole('listbox')).not.toContainText('L0 ·');
});
test('abort and reset',async({page})=>{await page.goto('/');await page.getByLabel('Repeat Count').fill('10');await page.getByRole('button',{name:'START',exact:false}).first().click();await page.getByTestId('confirm-programming-start').click();await page.getByRole('button',{name:'ABORT'}).click();await expect(page.locator('[data-site-state="cancelled"]')).toHaveCount(64);await page.getByRole('button',{name:'RESET DEMO'}).click();await expect(page.locator('[data-site-state="ready"]')).toHaveCount(64)});
