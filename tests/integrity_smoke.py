"""Integrity verifier regression with synthetic mutation in its own temporary copies."""
import hashlib,json,os,pathlib,shutil,subprocess,sys,tempfile,unittest
ROOT=pathlib.Path(__file__).resolve().parents[1]
class IntegritySmoke(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(prefix="asg-integrity-test-")
  self.root=pathlib.Path(self.tmp.name)/"testcopy"
  self.root.mkdir()
  shutil.copytree(ROOT/"source",self.root/"source")
  for f in ("verify_source.py","SOURCE_MANIFEST.json"):
   shutil.copyfile(ROOT/f,self.root/f)
 def tearDown(self): self.tmp.cleanup()
 def verified(self, mode, accepted):
  env={**os.environ,"PYTHONDONTWRITEBYTECODE":"1","PYTHONOPTIMIZE":"2" if mode=="environment" else "0"}
  args=[sys.executable,"-B"]
  if mode=="flag": args+=["-O"]
  rc=subprocess.run([*args,str(self.root/"verify_source.py")],env=env,capture_output=True,text=True)
  if accepted:
   self.assertEqual(rc.returncode,0,rc.stderr);self.assertIn("Verified 13",rc.stdout)
  else:
   self.assertNotEqual(rc.returncode,0,rc.stdout);self.assertNotIn("Verified 13",rc.stdout)
 def reject_all_modes(self):
  for mode in ("normal","flag","environment"):
   with self.subTest(mode=mode): self.verified(mode,False)
 def modify_manifest(self,func):
  p=self.root/"SOURCE_MANIFEST.json";m=json.loads(p.read_text());func(m);p.write_text(json.dumps(m))
 def test_01_good_all_modes(self):
  for mode in ("normal","flag","environment"): self.verified(mode,True)
 def test_02_one_byte_change(self):
  p=self.root/"source/server_produce.py"; raw=p.read_bytes(); i=raw.index(b" ");p.write_bytes(raw[:i]+b"\t"+raw[i+1:]); self.reject_all_modes()
 def test_03_missing_source(self):
  (self.root/"source/server_voice.py").unlink();self.reject_all_modes()
 def test_04_unlisted_source(self):
  (self.root/"source/extra.py").write_text("pass\n");self.reject_all_modes()
 def test_05_duplicate_manifest_entry(self):
  self.modify_manifest(lambda m:m["files"].__setitem__(0,m["files"][1]));self.reject_all_modes()
 def test_06_traversal(self):
  self.modify_manifest(lambda m:m["files"][0].__setitem__("file","source/../verify_source.py"));self.reject_all_modes()
 def test_07_invalid_hash_metadata(self):
  self.modify_manifest(lambda m:m["files"][0].__setitem__("sha256","not-a-hash"));self.reject_all_modes()
 def test_08_symlink_source(self):
  p=self.root/"source/server_produce.py";outside=self.root/"outside.py";p.rename(outside)
  try:p.symlink_to(outside)
  except OSError as exc:self.skipTest(str(exc))
  self.reject_all_modes()
 def test_09_symlink_directory(self):
  p=self.root/"source";outside=self.root/"outside";p.rename(outside)
  try:p.symlink_to(outside,target_is_directory=True)
  except OSError as exc:self.skipTest(str(exc))
  self.reject_all_modes()
 def test_10_symlink_manifest(self):
  p=self.root/"SOURCE_MANIFEST.json";outside=self.root/"moved.json";p.rename(outside)
  try:p.symlink_to(outside)
  except OSError as exc:self.skipTest(str(exc))
  self.reject_all_modes()
 def test_11_syntax_check_even_matching_hash(self):
  p=self.root/"source/server_render.py";raw=b"def !!!";p.write_bytes(raw)
  def mutate(m):
   row=next(r for r in m["files"] if r["file"]=="source/server_render.py")
   row.update(sha256=hashlib.sha256(raw).hexdigest(),bytes=len(raw))
  self.modify_manifest(mutate);self.reject_all_modes()
if __name__=="__main__":unittest.main(verbosity=2)

