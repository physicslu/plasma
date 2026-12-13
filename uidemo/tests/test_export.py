import pathlib, tempfile, sqlite3, json, unittest, sys, hashlib
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'tools'))
from export_catalog import export
class ExportTest(unittest.TestCase):
 def test_projection(self):
  with tempfile.TemporaryDirectory() as d:
   db=pathlib.Path(d)/'fixture.db'; rev='a'*64
   with sqlite3.connect(db) as c:
    c.executescript('CREATE TABLE active_catalog_revision(singleton,revision_sha256); CREATE TABLE catalog_records(revision_sha256,vendor_key,icpn_key,record_json,qualification_json);')
    c.execute('INSERT INTO active_catalog_revision VALUES (1,?)',(rev,))
    for level in range(4):
     r=dict(vendor='Fixture',identifier=f'FIX-{level}',identifier_kind='manufacturer_part_number',production_admitted=True,family='F',source_reference='PRIVATE')
     q=dict(catalog_level=level,catalog_level_state=('DISCOVERED','PROGRAMMING_CANDIDATE','PROGRAMMABLE','PLASMA_VERIFIED')[level],job_selectable=level>=2)
     c.execute('INSERT INTO catalog_records VALUES (?,?,?,?,?)',(rev,'fixture',r['identifier'],json.dumps(r),json.dumps(q)))
   out=pathlib.Path(d)/'out'; m=export(db,out,'b'*40); self.assertEqual(m['public_count'],3); self.assertEqual(m['level_counts'],{'1':1,'2':1,'3':1}); shard=m['shards'][0]; payload=(out/shard['file']).read_bytes(); self.assertEqual(hashlib.sha256(payload).hexdigest(),shard['sha256']); self.assertNotIn(b'PRIVATE',payload); self.assertNotIn(b'FIX-0',payload); self.assertFalse(json.loads(payload)[0]['job_selectable'])
   with self.assertRaises(FileExistsError): export(db,out,'b'*40)
if __name__=='__main__':unittest.main()
