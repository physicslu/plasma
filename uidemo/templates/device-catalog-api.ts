// Browser-only transport for the original product ICPickerField and useICSelection.
import {StaticCatalog,searchRows,type Manifest,type Row} from '../src/catalog';
export type DeviceSearchResult=Row & {identifier:string;catalog_level:1|2|3;backend:{mapping_status:string}};
export type DeviceSearchResponse={results:DeviceSearchResult[];local_results:DeviceSearchResult[];total_count:number;catalog_size:number};
const catalog=new StaticCatalog('/catalog/');
let snapshot:Promise<{manifest:Manifest;rows:Row[]}>|undefined;
function load(){
 if(!snapshot)snapshot=(async()=>{
  const manifest=await catalog.manifest();
  const rows=(await Promise.all(manifest.shards.map(s=>catalog.vendor(manifest,s.vendor)))).flat();
  if(rows.length!==manifest.public_count)throw Error('Catalog count mismatch');
  return {manifest,rows};
 })().catch(e=>{snapshot=undefined;throw e});
 return snapshot;
}
export async function searchDevices(query:string,options:{limit?:number;offset?:number;levels?:Array<1|2|3>;signal?:AbortSignal}={}):Promise<DeviceSearchResponse>{
 options.signal?.throwIfAborted();
 const {manifest,rows}=await load();
 options.signal?.throwIfAborted();
 const q=query.trim().toLowerCase();
 const rank=(r:Row)=>r.icpn.toLowerCase()===q?0:r.icpn.toLowerCase().startsWith(q)?1:2;
 const results=searchRows(rows,q).filter(r=>(options.levels??[1,2,3]).includes(r.qualification_level)).sort((a,b)=>rank(a)-rank(b)||a.icpn.localeCompare(b.icpn)||a.vendor.localeCompare(b.vendor));
 const start=options.offset??0;
 return {results:results.slice(start,start+(options.limit??8)).map(r=>({...r,identifier:r.icpn,catalog_level:r.qualification_level,backend:{mapping_status:r.mapping_status??'Not published'}})),local_results:[],total_count:results.length,catalog_size:manifest.public_count};
}
