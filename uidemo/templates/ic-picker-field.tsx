// Demo adapter for the product ProgrammingJobPanel's IC Picker slot.
import {useEffect,useMemo,useState} from 'react';
import {StaticCatalog,searchRows,type Manifest,type Row} from '../../src/catalog';
import './ic-picker-field.css';
const catalog=new StaticCatalog('/catalog/');
export function ICPickerField({value,onChange,disabled=false,placeholder='Search admitted ICPN...',levels=[2,3]}:{value:Row|null;onChange:(row:Row|null)=>void;disabled?:boolean;placeholder?:string;levels?:number[]}){
 const [manifest,setManifest]=useState<Manifest|null>(null),[vendor,setVendor]=useState(''),[rows,setRows]=useState<Row[]>([]),[q,setQ]=useState(''),[open,setOpen]=useState(false),[error,setError]=useState('');
 useEffect(()=>{let active=true;catalog.manifest().then(m=>{if(active)setManifest(m)}).catch(()=>{if(active)setError('Catalog unavailable')});return()=>{active=false}},[]);
 useEffect(()=>{let active=true;setRows([]);if(manifest&&vendor){setError('');catalog.vendor(manifest,vendor).then(r=>{if(active)setRows(r)}).catch(()=>{if(active)setError('Catalog unavailable')})}return()=>{active=false}},[manifest,vendor]);
 const matches=useMemo(()=>searchRows(rows,q).filter(r=>levels.includes(r.qualification_level)).slice(0,100),[rows,q,levels]);
 return <div className="icPicker" data-selected={!!value}>
 <select aria-label="Manufacturer" value={vendor} disabled={disabled||!manifest} onChange={e=>{setVendor(e.target.value);onChange(null);setQ('');setOpen(true)}}><option value="">Select manufacturer</option>{manifest?.shards.map(s=><option key={s.vendor}>{s.vendor}</option>)}</select>
 <div className="icPickerInput"><input aria-label="Target IC" value={value?.icpn??q} placeholder={placeholder} disabled={disabled} onFocus={()=>setOpen(true)} onChange={e=>{onChange(null);setQ(e.target.value);setOpen(true)}}/><span>⌄</span></div>
 {error&&<div role="alert">{error}</div>}
 {open&&!disabled&&vendor&&<div className="icPickerMenu" role="listbox" aria-label="Target IC search results">
 {matches.map(r=><button key={r.icpn} type="button" role="option" aria-selected={value?.icpn===r.icpn} onClick={()=>{onChange(r);setQ(r.icpn);setOpen(false)}}><b>{r.icpn}</b><span>{r.vendor} · {r.family}</span><small>L{r.qualification_level} · {r.package??'—'} · {r.flash_size??'—'}{r.job_selectable?'':' · Query only'}</small></button>)}
 {!matches.length&&<span>No matching ICPN</span>}<button type="button" onClick={()=>setOpen(false)}>Close</button></div>}</div>
}
