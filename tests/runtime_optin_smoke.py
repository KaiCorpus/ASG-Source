"""Offline explicit service opt-in boundary tests; never call external services."""
import os,sys,unittest,json,tempfile,hashlib
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"source"))
import server_worker as worker
import server_playlist as playlist
import server_authorize as oauth
import server_publish as pub

class RuntimeOptIn(unittest.TestCase):
 def test_01_worker_nonprepare_disabled_before_any_ledger_or_token(self):
  with patch.dict(os.environ,{},clear=True),patch.object(worker,"merge_receipts",side_effect=AssertionError("ledger read")),patch.object(worker,"recover_public_intents",side_effect=AssertionError("network")),patch.object(pub,"token_file",side_effect=AssertionError("credential path accessed")):
   self.assertEqual(worker.cycle(Path("."),{},lambda:None,False),{"status":"held","reason":"youtube_disabled"})
   self.assertEqual(worker.tick(False),{"status":"held","reason":"youtube_disabled"})
 def test_02_playlist_disabled_before_ledger_or_token(self):
  with patch.dict(os.environ,{},clear=True),patch.object(Path,"glob",side_effect=AssertionError("ledger scan")),patch.object(pub,"YouTube",side_effect=AssertionError("network")):
   self.assertEqual(playlist.maintain(),{"status":"held","reason":"youtube_disabled"})
 def test_03_oauth_disabled_before_credential_read_or_listener(self):
  values={"ATH_PRIVACY_POLICY_URL":"https://policy.demo-asg.org/privacy","ATH_TERMS_URL":"https://policy.demo-asg.org/terms"}
  with patch.dict(os.environ,values,clear=True),patch.object(Path,"read_text",side_effect=AssertionError("credential read")),patch.object(oauth,"HTTPServer",side_effect=AssertionError("listener")):
   with self.assertRaisesRegex(pub.PublishIssue,"youtube_disabled"):
    oauth.authorize(0)
 def test_04_worker_playlist_reject_incomplete_or_malformed_receipts(self):
  event="synthetic-event"
  chan="UC"+"A"*22
  malformed={"status":"published","privacy_status":"public","channel_id":chan,"event_id":event,"video_id":"SYNTH000001","published_at":"2026-01-01T00:00:00+00:00","verified_at":"2026-01-02T00:00:00+00:00"}
  with patch.object(pub,"CHANNEL_ID",chan):
   self.assertFalse(worker.verified(malformed))
   self.assertFalse(playlist.valid(malformed,Path(hashlib.sha256(event.encode()).hexdigest())))
   with tempfile.TemporaryDirectory(prefix="asg-mock-ledger-") as folder:
    p=Path(folder)
    (p/"server_publications.json").write_text(json.dumps([malformed]))
    with self.assertRaisesRegex(ValueError,"invalid publication index"):
     worker.merge_receipts(p,p/"no-ledger")
if __name__=="__main__":unittest.main(verbosity=2)

