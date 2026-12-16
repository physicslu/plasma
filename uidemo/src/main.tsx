import {useEffect,useRef,useState} from 'react';
import {createRoot} from 'react-dom/client';
import {I18nProvider,useI18n} from '../.generated/i18n';
import ThemeSwitch from '../.generated/theme-switch';
import {PLASMA_PRODUCT_VERSION} from '../.generated/product-version';
import {OperatorPanel} from '../.generated/operator-ui/operator-panel';
import {BatchSummary,type OperatorKpi} from '../.generated/operator-ui/batch-summary';
import {ProgrammingJobPanel} from '../.generated/operator-ui/programming-job-panel';
import {OperatorLogPanel,type OperatorLogEntry} from '../.generated/operator-ui/operator-log-panel';
import {appendDemoLog,resetDemoLog} from '../.generated/operator-ui/production-log-api';
import MockRuntimeSettingsPanel from '../.generated/engineering/mock-runtime-settings';
import type {MockRuntimeSettings} from '../.generated/mock-runtime-api';
import {Simulator,siteKey,type Operation,type Policy} from './simulator';
import type {DeviceSearchResult} from '../.generated/device-catalog-api';
import '../.generated/globals.css';
import '../.generated/fleet/factory-console-v2.css';
import '../.generated/global-nav.css';
import './demo.css';

const ppus=Array.from({length:8},(_,i)=>i+1);
const keysFor=(p:number)=>ppus.map(s=>siteKey(p,s));
const all=ppus.flatMap(keysFor);
const ops:Operation[]=['erase','program','verify'];
type Batch={keys:string[];repeat:number;replaceIc:boolean;started:number;seed:number;revision:number};
const timeLabel=(ms:number)=>[Math.floor(ms/3600000),Math.floor(ms/60000)%60,Math.floor(ms/1000)%60].map(n=>String(n).padStart(2,'0')).join(':');
function App(){
 const {locale,setLocale,t}=useI18n();
 const tr=(zh:string,en:string)=>locale==='zh-TW'?zh:en;
 const syntheticTarget=tr('預設模擬目標（可另選料號）','Synthetic demo target (optional override)');
 const sim=useRef(new Simulator()).current;
 const [sites,setSites]=useState(sim.snapshot()),[stats,setStats]=useState(sim.stats()),[selection,setSelection]=useState(all),[draft,setDraft]=useState(all),[production,setProduction]=useState(all);
 const [target,setTarget]=useState<DeviceSearchResult|null>(null),[operations,setOperations]=useState(ops),[repeat,setRepeat]=useState('1'),[retry,setRetry]=useState('0'),[stop,setStop]=useState(''),[replaceIc,setReplaceIc]=useState(true);
 const [source,setSource]=useState<'image'|'bundle'>('image'),[file,setFile]=useState<File|null>(null),[collapsed,setCollapsed]=useState(false),[setup,setSetup]=useState(false),[operationView,setOperationView]=useState(false);
 const [log,setLog]=useState<OperatorLogEntry[]>([]),[batch,setBatch]=useState<Batch|null>(null),[notice,setNotice]=useState(''),[elapsed,setElapsed]=useState(0),[marks,setMarks]=useState<string[]>([]),[settings,setSettings]=useState<MockRuntimeSettings|null>(null);
 const running=stats.running;
 const waiting=sites.filter(s=>s.state==='WAITING').map(s=>siteKey(s.ppu,s.site));
 const continuing=batch?.keys.length===1?waiting:waiting.filter(k=>marks.includes(k));
 const addLog=(text:string)=>{const e=appendDemoLog(text);setLog(l=>[e,...l].slice(0,500))};
 const refresh=()=>{setSites(sim.snapshot());setStats(sim.stats())};
 useEffect(()=>{
  if(!running||!batch)return;
  let previous=performance.now();
  const timer=setInterval(()=>{
   const now=performance.now();sim.tick(Math.max(1,now-previous));previous=now;
   refresh();setElapsed(Date.now()-batch.started);
   const s=sim.stats();if(!s.running)addLog('Simulation complete · PASS '+s.pass+' · FAIL '+s.fail);
  },50);
  return()=>clearInterval(timer);
 },[running,sim,batch]);
 const imageValid=!file||(file.size>0&&file.size<=(source==='image'?1048576:1310720));
 const valid=!!settings&&selection.length>0&&operations.length>0&&!(operations.includes('erase')&&operations.includes('verify')&&!operations.includes('program'))&&(!target||target.job_selectable)&&Number.isInteger(Number(repeat))&&Number(repeat)>=1&&Number(repeat)<=10000&&retry.trim()!==''&&Number.isInteger(Number(retry))&&Number(retry)>=0&&Number(retry)<=5&&(!stop||Number(stop)<=selection.length)&&imageValid&&(source==='image'||file!==null||!operations.some(o=>o==='program'||o==='verify'));
 const toggle=(keys:string[],change:(fn:(v:string[])=>string[])=>void)=>change(v=>keys.every(k=>v.includes(k))?v.filter(k=>!keys.includes(k)):[...new Set([...v,...keys])]);
 const start=()=>{
  try{
   if(waiting.length){if(!continuing.length)return;sim.continueSites(continuing);setMarks(m=>m.filter(k=>!continuing.includes(k)));refresh();addLog('CONTINUE · '+continuing.join(', '));return}
   if(!valid||!settings)return;
   const seed=settings.seed.mode==='fixed'?settings.seed.fixed_seed??1:crypto.getRandomValues(new Uint32Array(1))[0];
   const policy:Policy={operations,repeat:Number(repeat),retry:Number(retry),replaceIc,stopThreshold:stop?Number(stop):undefined,seed,imageBytes:file?.size??settings.default_image_size_bytes,errorPerMille:settings.enabled?Object.fromEntries(Object.entries(settings.operations).map(([k,v])=>[k,v.error_rate_per_mille])):{},timings:settings.enabled?Object.fromEntries(Object.entries(settings.operations).map(([k,v])=>[k,{baseMs:v.base_time_ms,throughput:v.throughput_bytes_per_second,jitterMs:v.jitter_ms}])):{}};
   sim.start(selection,policy);
   setNotice('');setMarks([]);setBatch({keys:[...selection],repeat:policy.repeat,replaceIc,started:Date.now(),seed,revision:settings.revision});setElapsed(0);
   refresh();addLog('START · '+selection.length+' Sites · '+(target?.icpn??'synthetic demo target')+' · profile rev '+settings.revision+' · seed '+seed);
  }catch(e){setNotice(String(e))}
 };
 const abort=()=>{sim.abort();setMarks([]);refresh();if(batch)setElapsed(Date.now()-batch.started);addLog('ABORT · simulation only')};
 const reset=()=>{sim.reset();refresh();setBatch(null);setLog([]);resetDemoLog();setNotice('');setMarks([]);setElapsed(0)};
 const label=(s:string)=>s==='SUCCESS'?'PASS':s==='FAULTED'?'FAIL':s==='WAITING'?'REPLACE IC':s;
 const state=waiting.length?'WAITING FOR IC':running?'RUNNING':batch?sites.some(s=>s.state==='CANCELLED')?'CANCELLED':sites.some(s=>s.state==='STOPPED')?'STOPPED':stats.fail?'PARTIAL / FAIL':'SUCCESS':!valid?(target&&!target.job_selectable?'PROGRAMMING UNAVAILABLE':'NOT READY'):'BATCH READY';
 const count=batch?.keys.length??selection.length,total=count*(batch?.repeat??(Number(repeat)||1)),manual=batch?.replaceIc??replaceIc;
 const kpis:OperatorKpi[]=[{key:'source',label:'SOURCE',value:'MOCK',tone:'info'},{key:'sites',label:'SITES',value:count},...(manual?[]:[{key:'physical',label:'MOCK PHYSICAL IC',value:count}]),{key:'total',label:manual?'MOCK TOTAL IC':'MOCK TOTAL CYCLES',value:total},{key:'processed',label:manual?'MOCK PROCESSED IC':'MOCK SETTLED CYCLES',value:stats.processed},{key:'pass',label:manual?'MOCK PASS IC':'MOCK PASS CYCLES',value:stats.pass,tone:'pass'},{key:'fail',label:manual?'MOCK FAIL IC':'MOCK FAIL CYCLES',value:stats.fail,tone:'fail'},{key:manual?'mock-yield':'cycle-pass-rate',label:manual?'MOCK YIELD':'MOCK CYCLE PASS RATE',value:stats.yield===null?'N/A':(stats.yield*100).toFixed(2)+'%',tone:'info'},{key:'batch-time',label:'BATCH TIME',value:timeLabel(elapsed)}];
 return <>
 <header className="globalAppNav"><div className="globalAppNavBrand"><span>P</span><b>PLASMA</b><small className="globalAppNavVersion">v{PLASMA_PRODUCT_VERSION} · UIDEMO</small></div><div className="globalNavControls"><nav className="globalProductNav"><a href="/" aria-current="page" onClick={e=>e.preventDefault()}>{t('mode.production')}</a></nav><ThemeSwitch className="globalThemeSwitch"/><div className="globalLocale" role="group" aria-label="Language"><button aria-pressed={locale==='zh-TW'} onClick={()=>setLocale('zh-TW')}>{t('locale.zh')}</button><button aria-pressed={locale==='en-US'} onClick={()=>setLocale('en-US')}>{t('locale.en')}</button></div></div></header>
 <main className="factoryConsoleV2" data-programming-backend="browser-simulation"><section className="factoryConsoleShell">
 <section className="factoryConsoleNotice" role="status"><b>{tr('公開展示 · 僅供模擬','PUBLIC DEMO · Simulation only')}</b><span>{tr('無 Manager、PPU 或實體燒錄。檔案及操作結果僅保留於此瀏覽器，請勿選取機密檔案。','No Manager, PPU or physical programming. Files and operation results remain in this browser. Do not select confidential files.')}</span></section>
 <header className="factoryConsoleHeader"><h1>{t('pmode.title')}</h1><div className="factoryProvider online"><i/><span>{tr('瀏覽器模擬器 · 8/8 READY','Browser simulator · 8/8 READY')}</span><b>PMode</b></div></header>
 <BatchSummary ariaLabel="Production Batch Summary" title={t('programming.batchSummary')} meta={(batch?'Current Batch':'Batch Preview')+' · Simulation · Cycles '+stats.processed+'/'+total+' settled'} items={kpis} actions={<button className="programmingOperationViewToggle" aria-pressed={operationView} onClick={()=>{if(operationView){setSetup(false);setCollapsed(false)}setOperationView(!operationView)}}>{t(operationView?'programming.setupView':'programming.operationView')}</button>}/>
 {!operationView&&<OperatorPanel number={1} title={t('pmode.systemSetup')} className={'productionSiteSelection '+(setup?'is-collapsed':'')} meta={'Production Set: '+production.length+' Sites / '+new Set(production.map(k=>k.split(':')[0])).size+' PPUs'} actions={<button className="selectionVisibilityButton" aria-expanded={!setup} onClick={()=>setSetup(!setup)}>{t(setup?'pmode.showSelection':'pmode.hideSelection')}</button>}>
 <p className="selectionHint">{t('pmode.productionSelectionHint')}</p><div className="productionTreeToolbar"><div><button disabled={running} onClick={()=>setDraft(all)}>{t('programming.selectAllPpus')}</button><button disabled={running} onClick={()=>setDraft([])}>{t('pmode.clearAll')}</button><button className="commitProductionSet" disabled={running||!draft.length} onClick={()=>{setProduction(draft);setSelection(draft)}}>{t('pmode.applySet')}</button></div><span>Draft · 1 F / {new Set(draft.map(k=>k.split(':')[0])).size} P / {draft.length} S</span></div>
 <div className="productionTree"><details className="productionTreeFacility"><summary><input type="checkbox" aria-label="Production Set mock-facility" checked={draft.length===64} disabled={running} onClick={e=>e.stopPropagation()} onChange={()=>toggle(all,setDraft)}/><b>mock-facility</b><small>{draft.length}/64 Sites</small></summary><div className="productionTreePpus">{ppus.map(p=><details className="productionTreePpu" key={p}><summary><input type="checkbox" aria-label={'Production Set PPU '+p} checked={keysFor(p).every(k=>draft.includes(k))} disabled={running} onClick={e=>e.stopPropagation()} onChange={()=>toggle(keysFor(p),setDraft)}/><b>MOCK · PPU {p}</b><small>{keysFor(p).filter(k=>draft.includes(k)).length}/8 Sites</small></summary><div className="productionTreeSites">{ppus.map(s=><label key={s} className={draft.includes(siteKey(p,s))?'selected':''}><input type="checkbox" aria-label={'Production Set PPU '+p+' Site '+s} checked={draft.includes(siteKey(p,s))} disabled={running} onChange={()=>toggle([siteKey(p,s)],setDraft)}/>SITE {s}</label>)}</div></details>)}</div></details></div>
 </OperatorPanel>}
 <ProgrammingJobPanel mode="production" title={t('pmode.programmingJob')} collapsed={operationView||collapsed} onToggleCollapsed={()=>{if(operationView)setOperationView(false);setCollapsed(!collapsed)}} expandLabel={t('pmode.showSelection')} collapseLabel={t('pmode.hideSelection')} targetDevice={target} onTargetChange={setTarget} targetDisabled={running} targetPlaceholder={syntheticTarget} targetLabel={t('pmode.targetIc')} targetLevels={[1,2,3]} profile={<small className="demoProfileSummary">{t('programming.profile')} · {tr('僅供展示 · NO_RESET（模擬）','Demo only · NO_RESET (simulated)')}</small>} imageLabel={t('programming.source')} source={{value:source,disabled:running,onChange:v=>{setSource(v);setFile(null)}}} image={{name:file?.name??(source==='image'?tr('自動產生 · demo-default.bin · ','Generated · demo-default.bin · ')+((settings?.default_image_size_bytes??65536)/1024)+' KiB':tr('選擇本機 Bundle','Choose local bundle')),hint:tr('僅在瀏覽器模擬；不會上傳或實際燒錄檔案。','Browser simulation only; contents are not uploaded or programmed.'),browseLabel:t('pmode.browse'),browseDisabled:running,inputDisabled:running,inputAriaLabel:'Production Programming file',accept:source==='image'?'.bin':'.zip',onFileChange:f=>setFile(f)}} operationsLabel={t('pmode.operations')} operations={ops.map(op=>({key:op,code:op[0].toUpperCase(),label:t('programming.'+op),checked:operations.includes(op),disabled:running,onChange:()=>setOperations(o=>o.includes(op)?o.filter(v=>v!==op):[...o,op])}))}
 policyLabel={t('pmode.batchPolicy')} policy={{repeatLabel:t('pmode.repeat'),repeatValue:repeat,repeatDisabled:running,repeatAriaLabel:'Repeat Count',onRepeatChange:setRepeat,replaceIc:{label:t('programming.replaceIc'),checked:replaceIc,disabled:running,ariaLabel:'Replace IC before next Cycle',onChange:setReplaceIc},retryLabel:t('pmode.retry'),retryValue:retry,retryDisabled:running,retryMax:5,retryAriaLabel:'Site Retry Limit',onRetryChange:setRetry,stopLabel:t('pmode.stopPolicy'),stopValue:stop,stopDisabled:running||!selection.length,stopAriaLabel:'Stop Policy',stopOptions:[{value:'',label:t('pmode.never')},...Array.from({length:selection.length},(_,i)=>({value:String(i+1),label:(i+1)+' Fail'}))],onStopChange:setStop,waitingNote:waiting.length?tr('更換模擬 IC，勾選 Site 後按開始繼續；其他 Site 保持等待。','Replace simulated ICs; mark Sites and press START to continue. Other Sites keep waiting.'):null}}
 startLabel={waiting.length?tr('繼續燒錄','START · CONTINUE'):t('pmode.start')} startDisabled={waiting.length?!continuing.length:running||!valid} onStart={start} startConfirmation={waiting.length?null:{identity:JSON.stringify([selection,target?.icpn,operations,repeat,retry,stop,replaceIc,source,settings?.revision]),file,rows:[[tr('目標','Targets'),selection.length+' Sites'],['IC',target?.icpn??syntheticTarget],[t('pmode.operations'),operations.map(op=>t('programming.'+op)).join(' → ')],[t('pmode.repeat'),repeat],[t('pmode.retry'),retry],[t('pmode.stopPolicy'),stop||t('pmode.never')],[t('programming.replaceIc'),replaceIc?tr('是','YES'):tr('否','NO')],[tr('Profile 版本','Profile revision'),String(settings?.revision??'—')]]}} statusLabel={t('pmode.batchStatus')} statusValue={state} abortLabel={t('pmode.abort')} abortDisabled={!running} onAbort={abort}/>
 {notice&&<div role="alert" className="factoryWarning">{notice}</div>}
 <OperatorPanel number={3} title={t('pmode.liveStatus')} className="factoryLiveStatus density-dense" meta={'Selected '+selection.length+'/'+production.length}>
 <div className="factoryLegend">{['ready','running','success','faulted','stopped','cancelled'].map(s=><span key={s}><i data-state={s}/>{label(s.toUpperCase())}</span>)}</div>
 <div className="factoryFacilityStack"><section className="factoryFacilityGroup" data-production-facility="mock-facility"><header><div className="factoryFacilitySelection"><input type="checkbox" aria-label="Batch select mock-facility" disabled={running} checked={production.every(k=>selection.includes(k))} onChange={()=>toggle(production,setSelection)}/><b>mock-facility</b></div><span>{new Set(production.map(k=>k.split(':')[0])).size} PPUs · {selection.length}/{production.length} Sites selected</span></header>
 <div className="factoryPpuRows">{ppus.filter(p=>production.some(k=>k.startsWith(p+':'))).map(p=><section className="factoryPpuRow" data-production-ppu={p} key={p}><header className="factoryPpuRowHeader"><input type="checkbox" aria-label={'Batch select PPU '+p} disabled={running} checked={production.filter(k=>k.startsWith(p+':')).every(k=>selection.includes(k))} onChange={()=>toggle(production.filter(k=>k.startsWith(p+':')),setSelection)}/><div><b>MOCK · PPU {p}</b><small>{selection.filter(k=>k.startsWith(p+':')).length}/{production.filter(k=>k.startsWith(p+':')).length} Sites selected</small></div></header><div className="factorySiteLedGrid">{sites.filter(s=>s.ppu===p&&production.includes(siteKey(p,s.site))).map(s=>{const k=siteKey(p,s.site),selected=selection.includes(k),status=s.state.toLowerCase();return <article key={k} data-production-site={s.site} data-site-state={status} data-batch-selected={selected} className={'factorySiteLedCard state-'+status+' '+(selected?'batch-selected':'batch-excluded')}><div className="factorySiteLedCardTop">{s.state==='WAITING'&&batch?.keys.length!==1?<input type="checkbox" aria-label={'PPU '+p+' Site '+s.site+' IC replaced'} checked={marks.includes(k)} onChange={()=>toggle([k],setMarks)}/>:<input type="checkbox" aria-label={'Batch select PPU '+p+' Site '+s.site} checked={selected} disabled={running} onChange={()=>toggle([k],setSelection)}/>}<b>SITE {s.site}</b></div><div className="factorySiteLed" data-state={status}><i/></div><small>{label(s.state)}{s.operation?' · '+s.operation[0].toUpperCase():''}</small></article>})}</div></section>)}</div></section></div>
 </OperatorPanel>
 <OperatorLogPanel number={4} title={t('pmode.factoryLog')} entries={log} clearLabel={t('pmode.clearLog')} onClear={()=>setLog([])} downloadFilenamePrefix="plasma-demo" filterAriaLabel="Production log filters" filterItemAriaLabelPrefix="Production log filter" logAriaLabel="Production batch log" className="productionOperatorLog"/>
 <OperatorPanel title={tr('公開展示','Public Demo')} actions={<button disabled={running} onClick={reset}>{tr('重設展示','RESET DEMO')}</button>}><small>{tr('僅供模擬。重設會清除此瀏覽器的批次及歷史 Log。',"Simulation only. Reset clears this browser's Batch and log history.")}</small></OperatorPanel>
 <MockRuntimeSettingsPanel onAppliedSettings={setSettings}/>
 </section></main></>
}
createRoot(document.getElementById('root')!).render(<I18nProvider><App/></I18nProvider>);
