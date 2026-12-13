// Browser-only display simulator. No product API, hardware, or real Job authority.
export type Operation = 'erase' | 'program' | 'verify' | 'read';
export type State = 'READY' | 'RUNNING' | 'WAITING' | 'SUCCESS' | 'FAULTED' | 'STOPPED' | 'CANCELLED';
export type Site = { ppu:number;site:number;state:State;operation:Operation|null;round:number;completed:number;failures:number;attempts:number;retries:number };
export type Timing = {baseMs:number;throughput:number;jitterMs:number};
export type Policy = { operations:Operation[];repeat:number;retry:number;errorPerMille:Partial<Record<Operation,number>>;seed:number;replaceIc?:boolean;stopThreshold?:number;imageBytes?:number;timings?:Partial<Record<Operation,Timing>> };
const order:Operation[]=['erase','program','verify','read'];
export function siteKey(ppu:number,site:number){return `${ppu}:${site}`;}
export class Simulator {
 private sites:Site[]=this.fresh();
 private policy:Policy|null=null;
 private sequence=0;
 private cursor=new Map<string,{op:number;failed:number;remaining:number}>();
 private fresh():Site[]{return Array.from({length:64},(_,i)=>({ppu:Math.floor(i/8)+1,site:i%8+1,state:'READY',operation:null,round:0,completed:0,failures:0,attempts:0,retries:0}));}
 snapshot(){return this.sites.map(s=>({...s}));}
 stats(){const pass=this.sites.reduce((a,s)=>a+s.completed,0),fail=this.sites.reduce((a,s)=>a+s.failures,0);return {pass,fail,processed:pass+fail,yield:pass+fail?pass/(pass+fail):null,running:this.sites.some(s=>s.state==='RUNNING'||s.state==='WAITING')};}
 private random(s:Site,op:Operation,domain:string){let x=2166136261;for(const ch of `${this.policy!.seed}:${this.sequence}:${siteKey(s.ppu,s.site)}:${s.round}:${op}:${s.attempts}:${domain}`)x=Math.imul(x^ch.charCodeAt(0),16777619)>>>0;x^=x>>>16;x=Math.imul(x,0x7feb352d)>>>0;x^=x>>>15;x=Math.imul(x,0x846ca68b)>>>0;x^=x>>>16;return x>>>0;}
 private duration(s:Site,op:Operation){const p=this.policy!,t=p.timings?.[op];return t?Math.max(25,Math.round(t.baseMs+(p.imageBytes??65536)*1000/t.throughput+(this.random(s,op,'timing')/0xffffffff*2-1)*t.jitterMs)):350;}
 start(keys:string[],p:Policy){
  if(this.stats().running)throw Error('BATCH_RUNNING');
  const valid=new Set(this.sites.map(s=>siteKey(s.ppu,s.site)));
  if(!keys.length||keys.some(k=>!valid.has(k))||new Set(keys).size!==keys.length)throw Error('INVALID_SELECTION');
  if(!p.operations.length||p.operations.some(op=>!order.includes(op))||new Set(p.operations).size!==p.operations.length||!Number.isInteger(p.repeat)||p.repeat<1||p.repeat>10000||!Number.isInteger(p.retry)||p.retry<0||p.retry>20||!Number.isSafeInteger(p.seed)||p.seed<0||Object.entries(p.errorPerMille).some(([op,v])=>!order.includes(op as Operation)||!Number.isInteger(v)||v<0||v>1000)||p.stopThreshold!==undefined&&(!Number.isInteger(p.stopThreshold)||p.stopThreshold<1||p.stopThreshold>keys.length)||p.imageBytes!==undefined&&(!Number.isSafeInteger(p.imageBytes)||p.imageBytes<0)||Object.entries(p.timings??{}).some(([op,t])=>!order.includes(op as Operation)||!Number.isSafeInteger(t.baseMs)||t.baseMs<0||!Number.isSafeInteger(t.throughput)||t.throughput<=0||!Number.isSafeInteger(t.jitterMs)||t.jitterMs<0))throw Error('INVALID_POLICY');
  this.policy={...p,operations:order.filter(op=>p.operations.includes(op)),errorPerMille:{...p.errorPerMille},timings:Object.fromEntries(Object.entries(p.timings??{}).map(([k,v])=>[k,{...v}]))};
  this.cursor.clear();this.sites=this.fresh();this.sequence++;
  const selected=new Set(keys);for(const s of this.sites){const k=siteKey(s.ppu,s.site);if(selected.has(k)){s.state='RUNNING';s.round=1;s.operation=this.policy.operations[0];this.cursor.set(k,{op:0,failed:0,remaining:this.duration(s,s.operation)});}}
 }
 // Immediate ticks preserve deterministic core tests. Browser ticks use elapsed time.
 tick(elapsedMs=Infinity){
  const p=this.policy;if(!p)return;
  if(!(elapsedMs>0))throw Error('INVALID_TICK');
  for(const s of this.sites){
   if(s.state!=='RUNNING')continue;
   const c=this.cursor.get(siteKey(s.ppu,s.site))!;c.remaining-=elapsedMs;if(c.remaining>0)continue;
   const op=p.operations[c.op];s.attempts++;
   if(this.random(s,op,'failure')%1000<(p.errorPerMille[op]??0)){
    if(c.failed<p.retry){c.failed++;s.retries++;c.remaining=this.duration(s,op);}else{s.failures++;s.state='FAULTED';s.operation=null;}
    continue;
   }
   c.failed=0;c.op++;
   if(c.op===p.operations.length){s.completed++;if(s.round===p.repeat){s.state='SUCCESS';s.operation=null;continue;}s.round++;c.op=0;if(p.replaceIc){s.state='WAITING';s.operation=null;continue;}}
   s.operation=p.operations[c.op];c.remaining=this.duration(s,s.operation);
  }
  if(p.stopThreshold!==undefined&&this.sites.filter(s=>s.state==='FAULTED').length>=p.stopThreshold){for(const s of this.sites)if(s.state==='RUNNING'||s.state==='WAITING'){s.state='STOPPED';s.operation=null;}}
 }
 continueSites(keys:string[]){
  if(!this.policy||!keys.length||new Set(keys).size!==keys.length||keys.some(k=>!this.sites.some(s=>siteKey(s.ppu,s.site)===k&&s.state==='WAITING')))throw Error('INVALID_CONTINUE');
  const selected=new Set(keys);for(const s of this.sites){const k=siteKey(s.ppu,s.site);if(selected.has(k)){s.state='RUNNING';s.operation=this.policy.operations[0];this.cursor.set(k,{op:0,failed:0,remaining:this.duration(s,s.operation)});}}
 }
 abort(){for(const s of this.sites)if(s.state==='RUNNING'||s.state==='WAITING'){s.state='CANCELLED';s.operation=null;}}
 reset(){if(this.stats().running)throw Error('BATCH_RUNNING');this.policy=null;this.cursor.clear();this.sites=this.fresh();}
}
