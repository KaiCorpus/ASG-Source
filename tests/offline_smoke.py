"""No-network, synthetic-only smoke tests on an unmodified ASG source copy."""
import importlib, json, os, shutil, sys, tempfile, unittest, socket, math, wave, hashlib
from pathlib import Path
from array import array
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
# Refuse ordinary connected network namespaces before creating scratch state.
# On Linux use the unshare command in SETUP.md; this is not a portable sandbox.
interfaces={line.split(':',1)[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:] if ':' in line}
if interfaces != {'lo'} or any(line.split()[1]=='00000000' for line in Path('/proc/net/route').read_text().splitlines()[1:]):
    raise SystemExit('Refusing to run: use a Linux network namespace with only loopback and no default route.')
TEST_DIR=Path(tempfile.mkdtemp(prefix='asg-offline-'))
SRC=TEST_DIR/'app'
shutil.copytree(ROOT/'source',SRC)
HOME=TEST_DIR/'home'
HOME.mkdir()
os.environ.update(HOME=str(HOME),NEWSROOM_SOURCES=str(TEST_DIR/'sources.json'),NEWS_AUTO_SELECT='0', NEWS_AUTO_DISCOVER='0', NEWSROOM_AUTO_INGEST='0', ATH_PHOTO_ARCHIVE=str(TEST_DIR/'synthetic-photos'), ATH_CODEX_BIN='/nonexistent/offline-disabled-codex')
os.environ.pop('ASG_YOUTUBE_TOKEN',None)
Path(os.environ['NEWSROOM_SOURCES']).write_text('[]')
sys.path.insert(0,str(SRC))
# Verify the isolated namespace cannot contact the host world (no target connection is attempted).
try:
    net=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
except PermissionError:
    print('Network socket creation denied')
else:
    print('Isolated namespace: default route absent:', not any(line.split()[1]=='00000000' for line in Path('/proc/net/route').read_text().splitlines()[1:]))
    assert not any(line.split()[1]=='00000000' for line in Path('/proc/net/route').read_text().splitlines()[1:])
    net.close()
from PIL import Image, ImageDraw
import newsroom, news_auto_queue as q, server_newsroom as desk, server_worker as worker, server_publish as pub, server_render as render, server_voice as voice, server_presentation as presentation, server_produce as produce
print('Scratch only (synthetic fixtures; remove this directory when finished):',TEST_DIR)
class Smoke(unittest.TestCase):
    def test_01_import_all(self):
        for path in SRC.glob('*.py'):
            with self.subTest(module=path.stem):
                importlib.import_module(path.stem)
    def test_02_fresh_db_and_disabled_selection(self):
        self.assertEqual(desk.poll()['status'],'ingest_disabled')
        self.assertFalse((q.DATA/'server_newsroom.sqlite3').exists())
        with patch.dict(os.environ, {'NEWSROOM_AUTO_INGEST':'1'}):
            self.assertEqual(desk.poll()['status'],'selection_disabled')
        with desk.NewsDatabase(q.DATA/'server_newsroom.sqlite3').db() as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            tables={r[0] for r in db.execute("select name from sqlite_master where type='table'")}
            self.assertTrue({'news_events','news_items','news_sources','news_decisions'}.issubset(tables))
            self.assertEqual(db.execute('select count(*) from news_sources').fetchone()[0],0)
    def test_03_worker_prepare_disabled(self):
        with patch.object(pub,'preflight',side_effect=AssertionError('preflight forbidden')),patch.object(pub,'publish_job',side_effect=AssertionError('publishing forbidden')),patch.object(worker,'produce',side_effect=AssertionError('production forbidden')):
            self.assertEqual(worker.tick(prepare_only=True)['status'],'selection_disabled')
        self.assertFalse((q.DATA/'server_uploads').exists())
    def test_04_missing_legacy_backend(self):
        with patch.object(newsroom,'_BACKEND_OVERRIDE',None):
            with self.assertRaises(ModuleNotFoundError) as cm: newsroom._backend()
            self.assertEqual(cm.exception.name,'town_backend')
    def test_05_missing_token_holds_without_network(self):
        with patch.dict(os.environ,{'ATH_YOUTUBE_ENABLED':'1'}),patch.object(pub,'CHANNEL_ID','UC'+'A'*22),patch.object(pub,'request',side_effect=AssertionError('network forbidden')):
            self.assertEqual(pub.preflight(TEST_DIR/'no-token.json'),{'status':'held','reason':'missing_or_incomplete_youtube_token'})
    def test_06_metadata_private(self):
        packet=pub.metadata_for({'title':'Synthetic fixture title','description':'Synthetic test only'})
        self.assertEqual(packet['status']['privacyStatus'],'private')
    def test_07_corrupt_state_fails_closed(self):
        p=TEST_DIR/'corrupt.json';p.write_text('not json')
        with self.assertRaises(ValueError): desk.read_state(p,{})
    def test_08_draft_rejects_incomplete(self):
        with self.assertRaises(produce.Hold): produce.validate_draft({'sufficient':True,'title':'Synthetic fixture title','beats':[]},[])
    def test_09_voice_paths_missing(self):
        runtime, approved=voice.locations()
        self.assertFalse(runtime.exists());self.assertFalse(approved.exists())
        with self.assertRaises(ValueError): voice.validated_request(['one','two'],[TEST_DIR/'same.wav',TEST_DIR/'same.wav'])
    def test_10_source_failure_and_recovery(self):
        source={'id':'synthetic','name':'Synthetic fixture','kind':'rss','tier':'independent','url':'https://feeds.bbci.co.uk/news/world/rss.xml','scope':'national','poll_minutes':15,'active':True,'licence_note':'synthetic only'}
        cfg=Path(os.environ['NEWSROOM_SOURCES'])
        cfg.write_text(json.dumps([source]))
        candidate=q.DATA/'server_candidate.json';candidate.write_text('{}')
        try:
            with patch.dict(os.environ,{'NEWSROOM_AUTO_INGEST':'1'}), patch.object(newsroom,'fetch_source',side_effect=OSError('synthetic network error')):
                result=desk.poll()
                self.assertEqual(result['status'],'all_feeds_failed')
                self.assertFalse(candidate.exists())
            now=datetime.now(timezone.utc).isoformat()
            item={'title':'Synthetic parliament passes a test budget bill','summary':'This is synthetic data only.','url':'https://example.invalid/story','published_at':now,'content_hash':hashlib.sha256(b'fixture').hexdigest(),'domain':'example.invalid','scope':'national','topics':['politics']}
            with patch.dict(os.environ,{'NEWSROOM_AUTO_INGEST':'1'}), patch.object(newsroom,'fetch_source',return_value=[item]):
                result=newsroom.ingest_all(sources=[source]);self.assertEqual(result['inserted'],1)
                result=newsroom.ingest_all(sources=[source]);self.assertEqual(result['inserted'],0)
        finally: cfg.write_text('[]')
    def test_11_wrong_channel_mock(self):
        c=object.__new__(pub.YouTube)
        with patch.object(c,'json',return_value=(200,{}, {'items':[{'id':'different-synthetic-channel'}]})):
            with self.assertRaisesRegex(pub.PublishIssue,'wrong_youtube_channel'): c.channel()
    def test_12_render_and_qc(self):
        job=TEST_DIR/'render-job';job.mkdir()
        stamp='2026-12-26T00:00:00+00:00'
        evidence=[{'id':'s1','outlet':'Synthetic source A','published_at':stamp,'url':'https://a.example.invalid/story'}, {'id':'s2','outlet':'Synthetic source B','published_at':stamp,'url':'https://b.example.invalid/story'}]
        photos=[]
        for index in range(2):
            img=Image.new('RGB',(640,640),('#314d62' if index==0 else '#675033'))
            draw=ImageDraw.Draw(img)
            draw.rectangle((40,50,580,330),fill=('#ddbb65' if index==0 else '#55b0cc'))
            draw.ellipse((100,175,500,590),fill='#f2efe3')
            draw.line((0,0,640,640),fill='#242536',width=16)
            path=job/f'fixture-{index}.png';img.save(path)
            photos.append({'file':path.name,'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'title':f'Synthetic fixture {index}','author':'Synthetic test','license':'Test fixture','source_url':f'https://example.invalid/photo/{index}','license_url':'https://example.invalid/license','label':'Illustrative photo · synthetic test','changes':'Created for offline smoke test'})
        beats=[{'heading':f'Test scene {i+1}','narration':'Synthetic offline test fixture only, not real news.','support':[{'source':'s1'},{'source':'s2'}]} for i in range(8)]
        used=[photos[i%2] for i in range(8)]
        edition={'title':'Synthetic test edition','beats':beats,'sources':evidence,'photos':used,'photo_review':{'approved':True,'photo_sha256_by_beat':[p['sha256'] for p in used]},'description':'Synthetic only\n'+presentation.photo_credits(used),'event_id':'synthetic-render'}
        def fake_voice(texts, paths):
            assert len(texts)==len(paths)==8
            # No music or cloned voice: deterministic non-musical test tone for audio/QC only.
            samples=array('h',(int(6400*math.sin(2*math.pi*397*i/24000)) for i in range(int(7.5*24000))))
            for p in paths:
                with wave.open(str(p),'wb') as w:
                    w.setparams((1,2,24000,0,'NONE','not compressed'));w.writeframes(samples.tobytes())
            return dict(voice.PROFILE)
        with patch.object(voice,'synthesize_batch',side_effect=fake_voice):
            qc=render.render(job,edition,[])
        qc.update(status='PASS',event_id='synthetic-render',sha256=hashlib.sha256((job/'final.mp4').read_bytes()).hexdigest())
        (job/'edition.json').write_text(json.dumps(edition));(job/'qc.json').write_text(json.dumps(qc))
        self.assertEqual(qc['width'],1080);self.assertEqual(qc['height'],1920);self.assertTrue(qc['full_decode'])
        self.assertTrue(presentation.presentation_passed(edition,qc))
        self.assertTrue(worker.prepared(job,'synthetic-render'))
        print('Actual synthetic render QC:',{k:qc[k] for k in ('duration_seconds','integrated_lufs','peak_dbtp','width','height','fps','audio_rate','verified_photo_frames')})
        self.assertFalse((q.DATA/'server_uploads').exists())
    def test_13_prepare_candidate_reuses_verified_render(self):
        # Exercise real prepare-only orchestration with deterministic selected-candidate
        # and producer substitutes. It does not call a model, newsroom URL, or publisher.
        fixture=TEST_DIR/'render-job'
        stamp=datetime.now(timezone.utc).isoformat()
        edition=json.loads((fixture/'edition.json').read_text())
        pinned_sources=[{'url':row['url'],'tier':'independent','title':'Synthetic source title','summary':'Synthetic source fixture'} for row in edition['sources']]
        candidate={'event_id':'synthetic-render','title':'Synthetic test edition','reason':'daily','reported_at':stamp,'selected_at':stamp,'event':{'sources':pinned_sources,'topics':[],'risk_flags':[]}}
        self.assertTrue(worker.matching_edition(candidate,candidate,datetime.now(timezone.utc),edition))
        def fake_produce(job):
            for name in ('edition.json','qc.json','final.mp4'):
                shutil.copyfile(fixture/name,job/name)
            return {'status':'PASS'}
        with patch.object(desk,'current_candidate',return_value=('candidate',candidate)), patch.object(worker,'produce',side_effect=fake_produce) as producer, patch.object(pub,'preflight',side_effect=AssertionError('preflight forbidden')), patch.object(pub,'publish_job',side_effect=AssertionError('publishing forbidden')):
            first=worker.tick(prepare_only=True)
            self.assertEqual(first['status'],'prepared',first)
            second=worker.tick(prepare_only=True)
            self.assertEqual(second['status'],'prepared',second)
            self.assertEqual(producer.call_count,1)
        self.assertFalse((q.DATA/'server_uploads').exists())
    def test_14_tampered_render_rejected(self):
        job=TEST_DIR/'render-job'
        with (job/'final.mp4').open('ab') as f: f.write(b'tamper')
        self.assertFalse(worker.prepared(job,'synthetic-render'))
if __name__=='__main__': unittest.main(verbosity=2)
