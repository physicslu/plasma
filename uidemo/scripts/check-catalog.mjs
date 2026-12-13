import {readFileSync,readdirSync} from 'node:fs';import {createHash} from 'node:crypto';
const root=new URL('../public/catalog/',import.meta.url);
const manifest=JSON.parse(readFileSync(new URL('manifest.json',root),'utf8'));
let total=0;const counts={1:0,2:0,3:0},keys=new Set();if(!/^[a-f0-9]{40}$/.test(manifest.source_commit)||!/^[a-f0-9]{64}$/.test(manifest.catalog_revision))throw Error('missing provenance');
for(const s of manifest.shards){if(!/^[a-f0-9]{16}\.json$/.test(s.file))throw Error('bad shard path');const bytes=readFileSync(new URL(s.file,root));if(createHash('sha256').update(bytes).digest('hex')!==s.sha256)throw Error('digest');const rows=JSON.parse(bytes);if(rows.length!==s.count)throw Error('count');for(const r of rows){const key=r.vendor.toLowerCase()+'\0'+r.icpn.toLowerCase();if(r.vendor!==s.vendor||![1,2,3].includes(r.qualification_level)||r.job_selectable!==(r.qualification_level>=2)||keys.has(key))throw Error('bad row');keys.add(key);counts[r.qualification_level]++;total++}}
if(!total||total!==manifest.public_count||[1,2,3].some(i=>counts[i]!==manifest.level_counts[i])||readdirSync(root).length!==manifest.shards.length+1)throw Error('bad manifest totals');
console.log(JSON.stringify({public_count:total,level_counts:counts,catalog_revision:manifest.catalog_revision}));
