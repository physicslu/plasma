// Copy only browser-safe presentation files from the product. No product write.
import { cpSync, mkdirSync, rmSync, copyFileSync, writeFileSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
const root=resolve(dirname(fileURLToPath(import.meta.url)),'..');
const source=resolve(root,'../controller/web/app'), out=resolve(root,'.generated');
rmSync(out,{recursive:true,force:true});
const files=['i18n.tsx','batch-readiness.ts','fleet/factory-console-v2.css','operator-ui/operator-panel.tsx','operator-ui/operator-panel.css','operator-ui/operator-design-contract.css','operator-ui/batch-summary.tsx','operator-ui/batch-summary.css','operator-ui/programming-job-panel.tsx','operator-ui/programming-job-controls.css','operator-ui/production-workflow-guidance.css','operator-ui/factory-live-density.css','operator-ui/programming-source-selector.tsx','operator-ui/programming-source-selector.css','devices/ic-picker-field.css','devices/ic-picker-field.tsx','devices/use-ic-selection.ts','devices/search-history.ts','global-nav.css','theme-switch.tsx','product-version.ts','operator-ui/operator-log-panel.tsx','operator-ui/operator-log-panel.css','operator-ui/settings-ui.tsx','operator-ui/settings-ui.css','operator-ui/operator-surface.tsx','operator-ui/operator-surface-primitives.css','engineering/mock-runtime-settings.tsx','engineering/mock-runtime-settings.css','globals.css'];
for(const f of files){mkdirSync(dirname(resolve(out,f)),{recursive:true});cpSync(resolve(source,f),resolve(out,f));}
mkdirSync(resolve(out,'engineering'),{recursive:true});
writeFileSync(resolve(out,'engineering/bundle-programming-api.ts'),'export type ProgrammingSource = "image" | "bundle";\n');
copyFileSync(resolve(root,'templates/device-catalog-api.ts'),resolve(out,'device-catalog-api.ts'));


for(const [src,dest] of [['mock-runtime-api.ts','mock-runtime-api.ts'],['production-log-api.ts','operator-ui/production-log-api.ts']])copyFileSync(resolve(root,'templates',src),resolve(out,dest));
writeFileSync(resolve(out,'workspace-session.ts'),'export function useWorkspaceSession(){return {apiBase:"browser-demo"}}\n');
// Only the generated copy is adapted; production files are never modified.
const global=resolve(out,'globals.css');writeFileSync(global,readFileSync(global,'utf8').replace('@import "tailwindcss";',''));
const settings=resolve(out,'engineering/mock-runtime-settings.tsx');let ui=readFileSync(settings,'utf8');
for(const [a,b] of [
 ['請確認已啟用 Managed Mock Fleet。','請重新載入展示網頁。'],
 ['Enable the managed Mock fleet.','Reload the public demo.'],
 ['Gateway server 保存','瀏覽器暫存'],
 ['server 解析','瀏覽器解析'],
 ['server 已接受','瀏覽器已套用'],
 ['Settings are persisted by the Gateway','Settings are held in browser memory'],
 ['Mock Runtime 用來驗證 Plasma 軟體流程，不需要實體 PPU/IC。','公開 Demo 僅模擬操作流程，不驗證產品軟體或硬體。'],
 ['Mock Runtime exercises Plasma software flows without a physical PPU or IC. The Gateway server persists one configuration used exclusively by Mock Demo.','The public demo simulates the operator workflow. Settings live in browser memory; no product software or hardware is exercised.'],
 ['Mock PASS 只能證明軟體 workflow / contract；不能宣稱 Z2、FPGA、socket、OpenOCD 或真實 IC programming 已驗證。','Demo PASS 僅為展示結果，不構成軟體、硬體或 IC 資格證據。'],
 ['A Mock PASS validates only the software workflow and contract. It does not validate Z2, FPGA, sockets, OpenOCD, or real IC programming.','A Demo PASS is illustrative only and validates neither product software nor physical programming.'],
 ['SERVER-AUTHORITATIVE SNAPSHOT SOURCE','BROWSER SESSION SNAPSHOT SOURCE']
])ui=ui.replaceAll(a,b);
writeFileSync(settings,ui);
const logs=resolve(out,'operator-ui/operator-log-panel.tsx');
writeFileSync(logs,readFileSync(logs,'utf8').replaceAll('Controller history (UTC)','Browser history (UTC)').replaceAll('Controller production history is unavailable','Browser demo history is unavailable'));

// Preserve the product component's literal theme type under the standalone strict TS config.
const theme=resolve(out,'theme-switch.tsx');
const themeUI=readFileSync(theme,'utf8');
const themeNeedle='useSyncExternalStore(subscribeTheme, readTheme, () => "light")';
if(!themeUI.includes(themeNeedle))throw new Error('Product ThemeSwitch signature changed');
writeFileSync(theme,themeUI.replace(themeNeedle,'useSyncExternalStore<Theme>(subscribeTheme, readTheme, () => "light")'));
