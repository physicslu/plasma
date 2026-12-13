// Browser session log. No Controller, Manager or durable production record.
import type {OperatorLogEntry,OperatorLogCategory} from './operator-log-panel';
type Event={seq:number;at:string;category:OperatorLogCategory;severity:'INFO'|'WARN'|'ERROR';message:string};
let seq=0;const events:Event[]=[];
export function productionLogEntry(e:Event):OperatorLogEntry{return{id:e.seq,text:new Date(e.at).toLocaleTimeString('en-GB')+'  ['+e.category+'] '+e.message,level:e.severity==='INFO'?'info':e.severity==='WARN'?'warn':'error',category:e.category}}
export function appendDemoLog(message:string,category:OperatorLogCategory='BAT',severity:Event['severity']='INFO'){const e={seq:++seq,at:new Date().toISOString(),category,severity,message};events.push(e);if(events.length>5000)events.shift();return productionLogEntry(e)}
export function resetDemoLog(){events.length=0;seq=0}
export async function getProductionLogHistory(date:string,before=0,limit=500){const matching=events.filter(e=>e.at.startsWith(date)&&(!before||e.seq<before));const page=matching.slice(-limit);return{events:page,next_before:matching.length>limit?page[0].seq:null}}
