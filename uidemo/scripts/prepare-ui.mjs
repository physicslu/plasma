// Copy only browser-safe presentation files from the product. No product write.
import { cpSync, mkdirSync, rmSync, copyFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
const root=resolve(dirname(fileURLToPath(import.meta.url)),'..');
const source=resolve(root,'../controller/web/app'), out=resolve(root,'.generated');
rmSync(out,{recursive:true,force:true});
const files=['i18n.tsx','batch-readiness.ts','fleet/factory-console-v2.css','operator-ui/operator-panel.tsx','operator-ui/operator-panel.css','operator-ui/operator-design-contract.css','operator-ui/batch-summary.tsx','operator-ui/batch-summary.css','operator-ui/programming-job-panel.tsx','operator-ui/programming-job-controls.css','operator-ui/production-workflow-guidance.css','operator-ui/factory-live-density.css','operator-ui/programming-source-selector.tsx','operator-ui/programming-source-selector.css','devices/ic-picker-field.css'];
for(const f of files){mkdirSync(dirname(resolve(out,f)),{recursive:true});cpSync(resolve(source,f),resolve(out,f));}
mkdirSync(resolve(out,'engineering'),{recursive:true});
writeFileSync(resolve(out,'engineering/bundle-programming-api.ts'),'export type ProgrammingSource = "image" | "bundle";\n');
writeFileSync(resolve(out,'device-catalog-api.ts'),'export type DeviceSearchResult = import("../src/catalog").Row;\n');
copyFileSync(resolve(root,'templates/ic-picker-field.tsx'),resolve(out,'devices/ic-picker-field.tsx'));
