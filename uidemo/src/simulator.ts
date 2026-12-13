// Public display only. Never connects to hardware or product APIs.
export type Operation = 'erase' | 'program' | 'verify' | 'read';
export type State = 'READY' | 'RUNNING' | 'SUCCESS' | 'FAULTED' | 'CANCELLED';
export type Site = { ppu: number; site: number; state: State; operation: Operation | null; round: number; completed: number; failures: number; attempts: number; retries: number };
export type Policy = { operations: Operation[]; repeat: number; retry: number; errorPerMille: Partial<Record<Operation, number>>; seed: number };
const order: Operation[] = ['erase','program','verify','read'];
export function siteKey(ppu:number,site:number) {return `${ppu}:${site}`;}
export class Simulator {
  private sites: Site[] = this.fresh();
  private policy: Policy | null = null;
  private selected = new Set<string>();
  private sequence = 0;
  private cursor = new Map<string,{op:number; failed:number}>();
  private fresh(): Site[] {return Array.from({length:64},(_,i)=>({ppu:Math.floor(i/8)+1,site:i%8+1,state:'READY',operation:null,round:0,completed:0,failures:0,attempts:0,retries:0}));}
  snapshot() {return this.sites.map(s=>({...s}));}
  stats() {const pass=this.sites.reduce((a,s)=>a+s.completed,0), fail=this.sites.reduce((a,s)=>a+s.failures,0);return {pass,fail,processed:pass+fail,yield:pass+fail?pass/(pass+fail):null,running:this.sites.some(s=>s.state==='RUNNING')};}
  start(keys:string[], p:Policy) {
    if(this.stats().running) throw Error('BATCH_RUNNING');
    const valid=new Set(this.sites.map(s=>siteKey(s.ppu,s.site)));
    if(!keys.length || keys.some(k=>!valid.has(k)) || new Set(keys).size!==keys.length) throw Error('INVALID_SELECTION');
    if(!p.operations.length || p.operations.some(op=>!order.includes(op)) || new Set(p.operations).size!==p.operations.length || !Number.isInteger(p.repeat)||p.repeat<1||p.repeat>10000||!Number.isInteger(p.retry)||p.retry<0||p.retry>20||!Number.isInteger(p.seed)||p.seed<0||p.seed>0xffffffff||Object.entries(p.errorPerMille).some(([op,v])=>!order.includes(op as Operation)||!Number.isInteger(v)||v<0||v>1000)) throw Error('INVALID_POLICY');
    this.policy={...p,operations:order.filter(op=>p.operations.includes(op)),errorPerMille:{...p.errorPerMille}};this.selected=new Set(keys);this.cursor.clear();this.sites=this.fresh();this.sequence++;
    for(const s of this.sites) {const k=siteKey(s.ppu,s.site);if(this.selected.has(k)){s.state='RUNNING';s.round=1;s.operation=this.policy.operations[0];this.cursor.set(k,{op:0,failed:0});}}
  }
  // One deterministic operation attempt per running Site per tick. UI owns its timer.
  tick() {
    const p=this.policy;if(!p)return;
    for(const s of this.sites){if(s.state!=='RUNNING')continue;const k=siteKey(s.ppu,s.site),c=this.cursor.get(k)!;const op=p.operations[c.op];s.attempts++;
      let x=p.seed>>>0; for(const ch of `${this.sequence}:${k}:${s.round}:${op}:${s.attempts}`){x=Math.imul(x^ch.charCodeAt(0),16777619)>>>0;}x^=x>>>16;x=Math.imul(x,0x7feb352d)>>>0;x^=x>>>15;x=Math.imul(x,0x846ca68b)>>>0;x^=x>>>16;
      if((x>>>0)%1000<(p.errorPerMille[op]??0)){if(c.failed<p.retry){c.failed++;s.retries++;}else{s.failures++;s.state='FAULTED';s.operation=null;}continue;}
      c.failed=0;c.op++;if(c.op===p.operations.length){s.completed++;if(s.round===p.repeat){s.state='SUCCESS';s.operation=null;continue;}s.round++;c.op=0;}s.operation=p.operations[c.op];
    }
  }
  abort(){for(const s of this.sites){if(s.state==='RUNNING'){s.state='CANCELLED';s.operation=null;}}}
  reset(){if(this.stats().running)throw Error('BATCH_RUNNING');this.policy=null;this.cursor.clear();this.selected.clear();this.sites=this.fresh();}
}
