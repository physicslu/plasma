#!/usr/bin/env python3
"""Project an already verified approved Product SQLite snapshot into public JSON.
Run against a standalone trusted snapshot, never a live customer database.
Does not independently validate source authority; publication approval is external.
"""
import argparse, collections, hashlib, json, pathlib, re, sqlite3

def export(db, out, commit):
    if not re.fullmatch(r'[0-9a-f]{40}',commit): raise ValueError('full source commit required')
    db=pathlib.Path(db).resolve(strict=True); out=pathlib.Path(out)
    with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as c:
        c.execute('PRAGMA query_only=ON'); c.execute('BEGIN')
        if c.execute('PRAGMA integrity_check').fetchone()!=('ok',): raise ValueError('bad SQLite integrity')
        rev,=c.execute('SELECT revision_sha256 FROM active_catalog_revision WHERE singleton=1').fetchone()
        if not re.fullmatch(r'[0-9a-f]{64}',rev): raise ValueError('invalid revision')
        groups=collections.defaultdict(list); counts=collections.Counter(); seen=set()
        for raw,qraw in c.execute('SELECT record_json, qualification_json FROM catalog_records WHERE revision_sha256=? ORDER BY vendor_key,icpn_key',(rev,)):
            r,q=json.loads(raw),json.loads(qraw); level=q['catalog_level']; vendor=r['vendor']; icpn=r['identifier']
            if type(level) is not int or level not in range(4) or q['catalog_level_state']!=('DISCOVERED','PROGRAMMING_CANDIDATE','PROGRAMMABLE','PLASMA_VERIFIED')[level] or q['job_selectable'] is not (level>=2): raise ValueError('qualification mismatch')
            if r['identifier_kind']!='manufacturer_part_number' or r['production_admitted'] is not True or not isinstance(vendor,str) or not vendor or not isinstance(icpn,str) or not icpn: raise ValueError('not admitted exact identity')
            key=(vendor.casefold(),icpn.casefold())
            if key in seen: raise ValueError('duplicate identity')
            seen.add(key)
            if level==0: continue
            row={'vendor':vendor,'icpn':icpn,'qualification_level':level,'job_selectable':level>=2}
            for field in ('family','subfamily','package','pin_count','flash_size','base_device','mapping_status'):
                v=r.get(field)
                if v is not None and not isinstance(v,str): raise ValueError('unexpected public field type: '+field)
                row[field]=v
            groups[vendor].append(row); counts[str(level)]+=1
        if not groups: raise ValueError('no public rows')
    out.mkdir(parents=True,exist_ok=False)
    shards=[]
    for vendor,rows in sorted(groups.items()):
        slug=hashlib.sha256(vendor.encode()).hexdigest()[:16]+'.json'
        payload=json.dumps(rows,ensure_ascii=False,separators=(',',':')).encode(); (out/slug).write_bytes(payload)
        shards.append({'vendor':vendor,'file':slug,'count':len(rows),'sha256':hashlib.sha256(payload).hexdigest()})
    manifest={'source_commit':commit,'catalog_revision':rev,'public_count':sum(counts.values()),'level_counts':{str(i):counts[str(i)] for i in (1,2,3)},'shards':shards}
    (out/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
    return manifest

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('db');p.add_argument('out');p.add_argument('--commit',required=True);a=p.parse_args();print(json.dumps(export(a.db,a.out,a.commit)))
