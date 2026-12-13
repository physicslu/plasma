// Public static catalog only. No Manager, BFF or qualification authority.
export type Row = {vendor:string;icpn:string;qualification_level:1|2|3;job_selectable:boolean;family:string|null;subfamily:string|null;package:string|null;pin_count:string|null;flash_size:string|null;base_device:string|null;mapping_status:string|null};
export type Shard = {vendor:string;file:string;count:number;sha256:string};
export type Manifest = {source_commit:string;catalog_revision:string;public_count:number;level_counts:Record<'1'|'2'|'3',number>;shards:Shard[]};
const hex=(v:unknown,n:number):v is string=>typeof v==='string'&&v.length===n&&/^[a-f0-9]+$/.test(v);
const count=(v:unknown):v is number=>typeof v==='number'&&Number.isSafeInteger(v)&&v>=0;
const nonempty=(v:unknown):v is string=>typeof v==='string'&&v.trim().length>0;
export function validateManifest(value:unknown):Manifest {
  const m=value as Manifest;
  if(!m||!hex(m.source_commit,40)||!hex(m.catalog_revision,64)||!count(m.public_count)||m.public_count===0||!m.level_counts||!['1','2','3'].every(k=>count(m.level_counts[k as '1'|'2'|'3']))||!Array.isArray(m.shards)||!m.shards.length)throw Error('INVALID_CATALOG_MANIFEST');
  const vendors=new Set<string>(), files=new Set<string>();let sum=0;
  for(const s of m.shards){if(!s||!nonempty(s.vendor)||!/^([a-f0-9]{16})\.json$/.test(s.file)||!hex(s.sha256,64)||!count(s.count)||s.count===0||vendors.has(s.vendor.toLowerCase())||files.has(s.file))throw Error('INVALID_CATALOG_SHARD');vendors.add(s.vendor.toLowerCase());files.add(s.file);sum+=s.count;}
  if(sum!==m.public_count||Object.values(m.level_counts).reduce((a,b)=>a+b,0)!==sum)throw Error('CATALOG_COUNT_MISMATCH');return m;
}
export async function verifyShard(bytes:Uint8Array, shard:Shard):Promise<Row[]> {
  const digest=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new Uint8Array(bytes).buffer)),x=>x.toString(16).padStart(2,'0')).join('');
  if(digest!==shard.sha256)throw Error('CATALOG_DIGEST_MISMATCH');
  const rows:unknown=JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(bytes));
  if(!Array.isArray(rows)||rows.length!==shard.count)throw Error('CATALOG_COUNT_MISMATCH');
  const keys=new Set<string>();const fields=['family','subfamily','package','pin_count','flash_size','base_device','mapping_status'] as const;
  for(const r of rows as Row[]){if(!r||r.vendor!==shard.vendor||!nonempty(r.icpn)||![1,2,3].includes(r.qualification_level)||r.job_selectable!==(r.qualification_level>=2)||fields.some(k=>r[k]!==null&&typeof r[k]!=='string')||keys.has(r.icpn.toLowerCase()))throw Error('INVALID_CATALOG_ROW');keys.add(r.icpn.toLowerCase());}
  return rows as Row[];
}
export function searchRows(rows:readonly Row[],query:string,jobOnly=false):Row[]{const q=query.trim().toLowerCase();return rows.filter(r=>(!jobOnly||r.job_selectable)&&[r.icpn,r.vendor,r.family,r.subfamily,r.package,r.base_device].some(v=>v?.toLowerCase().includes(q)));}
export class StaticCatalog {
  constructor(private base:string='./catalog/',private request:typeof fetch=(input,init)=>globalThis.fetch(input,init)){}
  async manifest():Promise<Manifest>{const res=await this.request(this.base+'manifest.json');if(!res.ok)throw Error('CATALOG_UNAVAILABLE');return validateManifest(await res.json());}
  async vendor(manifest:Manifest,vendor:string):Promise<Row[]>{const s=validateManifest(manifest).shards.find(s=>s.vendor===vendor);if(!s)throw Error('UNKNOWN_VENDOR');const res=await this.request(this.base+s.file);if(!res.ok)throw Error('CATALOG_UNAVAILABLE');return verifyShard(new Uint8Array(await res.arrayBuffer()),s);}
}
