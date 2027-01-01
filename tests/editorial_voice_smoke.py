"""Offline editorial subprocess, evidence and local narration interface probes.
Uses synthetic text and generated test PCM, never Codex/Qwen/service credentials.
Run in the isolated namespace described in SETUP.md.
"""
import json, os, shutil, sys, tempfile, unittest, wave
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from copy import deepcopy

ROOT=Path(__file__).resolve().parents[1]
interfaces={line.split(':',1)[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:] if ':' in line}
if interfaces != {'lo'} or any(line.split()[1]=='00000000' for line in Path('/proc/net/route').read_text().splitlines()[1:]):
    raise SystemExit('Refusing to run: use a network namespace with only loopback and no default route.')
SCRATCH=Path(tempfile.mkdtemp(prefix='asg-editorial-voice-'))
APP=SCRATCH/'app'
shutil.copytree(ROOT/'source',APP)
HOME=SCRATCH/'home';HOME.mkdir()
for key in ('ASG_YOUTUBE_TOKEN','OPENAI_API_KEY','CODEX_HOME','HF_TOKEN','HUGGINGFACE_HUB_TOKEN'):
    os.environ.pop(key,None)
os.environ.update(HOME=str(HOME), NEWS_AUTO_SELECT='0', NEWS_AUTO_DISCOVER='0', NEWSROOM_AUTO_INGEST='0',
                  NEWSROOM_SOURCES=str(SCRATCH/'sources.json'), ATH_EDITOR_MODEL='synthetic-model')
Path(os.environ['NEWSROOM_SOURCES']).write_text('[]')
sys.path.insert(0,str(APP))
from PIL import Image
import server_produce as produce, server_voice as voice, server_photos as photos

def stub(path, body):
    path.write_text('#!'+sys.executable+'\n'+body,encoding='utf-8')
    path.chmod(0o700)
    return path

EDITOR=stub(SCRATCH/'fake-codex',"""import json, os, sys
from pathlib import Path
a=sys.argv[1:]
assert a[0:3]==['--ask-for-approval','never','exec']
for flag in ['--ignore-user-config','--skip-git-repo-check','--ephemeral','--json','--output-schema','-o','--model']:
    assert flag in a,flag
assert a[a.index('--sandbox')+1]=='read-only'
assert a[a.index('--model')+1]=='synthetic-model'
assert a[-1]=='-'
assert 'mcp_servers={}' in a and 'web_search="disabled"' in a
assert 'OPENAI_API_KEY' not in os.environ and 'CODEX_HOME' not in os.environ
schema=json.loads(Path(a[a.index('--output-schema')+1]).read_text())
prompt=sys.stdin.read()
assert 'untrusted data' in prompt and '\\nDATA\\n' in prompt
p=json.loads(prompt.split('\\nDATA\\n',1)[1])
mode=p.get('mode','ok')
if p.get('image_expected'):
    assert '--image' in a and Path(a[a.index('--image')+1]).is_file()
else:
    assert '--image' not in a
if mode in ('quota','auth','unsupported'):
    print({'quota':'usage limit','auth':'not logged in','unsupported':'unexpected argument'}[mode],file=sys.stderr)
    sys.exit(1)
print(json.dumps({'type':'thread.started','thread_id':'synthetic-thread'}))
print(json.dumps({'type':'turn.started'}))
if mode=='tool':
    print(json.dumps({'type':'item.completed','item':{'id':'synthetic-tool','type':'command_execution'}}))
elif mode=='malformed_event':
    print('not json')
else:
    print(json.dumps({'type':'item.completed','item':{'id':'synthetic-answer','type':'agent_message','text':'synthetic answer'}}))
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':2,'cached_input_tokens':0,'output_tokens':2}}))
o=Path(a[a.index('-o')+1])
if mode=='invalid_response':
    o.write_text('not json')
elif mode!='missing_response':
    o.write_text(json.dumps(p.get('response',{'fixture':'success'})))
""")
os.environ['ATH_CODEX_BIN']=str(EDITOR)
os.environ['ATH_EDITOR_ENABLED']='1'

def draft_fixture():
    excerpt='The synthetic council approved a fictional test budget.'
    reports=[{'id':'S1','publisher':'source-a','title':excerpt,'summary':'','article':excerpt},
             {'id':'S2','publisher':'source-b','title':excerpt,'summary':'','article':excerpt}]
    support=[{'source':r['id'],'excerpt':excerpt} for r in reports]
    draft={'sufficient':True,'title':'Synthetic council approves test budget',
           'beats':[{'heading':'Test budget','narration':'A completely fictional test budget was approved.','support':deepcopy(support)} for _ in range(8)]}
    return draft,reports

class EditorialVoice(unittest.TestCase):
    def call_editor(self,mode='ok',image=None):
        return produce.editor('Synthetic test instructions.',{'mode':mode,'image_expected':image is not None},produce.obj(fixture=produce.STRING),image=image)
    def test_01_real_editor_subprocess_and_json(self):
        self.assertEqual(self.call_editor(),{'fixture':'success'})
    def test_02_image_path_and_model(self):
        p=SCRATCH/'synthetic-image.png';Image.new('RGB',(16,16),'blue').save(p)
        self.assertEqual(self.call_editor(image=p),{'fixture':'success'})
    def test_03_quota_is_classified(self):
        with self.assertRaisesRegex(produce.EditorialUnavailable,'usage limit'): self.call_editor('quota')
    def test_04_auth_failure_is_classified(self):
        with self.assertRaisesRegex(produce.EditorialUnavailable,'requires authentication'): self.call_editor('auth')
    def test_05_unsupported_flag_is_classified(self):
        with self.assertRaisesRegex(produce.EditorialUnavailable,'does not support'): self.call_editor('unsupported')
    def test_06_tool_events_are_rejected(self):
        with self.assertRaisesRegex(produce.EditorialUnavailable,'attempted a tool'): self.call_editor('tool')
    def test_07_invalid_response_and_event_fail(self):
        for mode in ('invalid_response','malformed_event'):
            with self.subTest(mode=mode), self.assertRaises(produce.EditorialUnavailable): self.call_editor(mode)
        with self.assertRaises(produce.EditorialUnavailable): self.call_editor('missing_response')
    def test_08_valid_draft_exact_support(self):
        draft,evidence=draft_fixture()
        self.assertEqual(produce.validate_draft(draft,evidence)['title'],draft['title'])
    def test_09_unsupported_first_claim_or_excerpt_held(self):
        draft,evidence=draft_fixture()
        draft['beats'][0]['support']=draft['beats'][0]['support'][:1]
        with self.assertRaisesRegex(produce.Hold,'publisher support'): produce.validate_draft(draft,evidence)
        draft,evidence=draft_fixture();draft['beats'][2]['support'][0]['excerpt']='Invented specific unsupported sentence'
        with self.assertRaisesRegex(produce.Hold,'inexact source excerpt'): produce.validate_draft(draft,evidence)
    def test_10_evidence_uses_allowlisted_dated_sources(self):
        now=datetime.now(timezone.utc)
        sources=[{'name':'BBC World','url':'https://www.bbc.com/synthetic-fixture','title':'Synthetic fixture','summary':'Synthetic fixture only','published_at':now.isoformat()},
                 {'name':'The Guardian World','url':'https://www.theguardian.com/synthetic-fixture','title':'Synthetic fixture','summary':'Synthetic fixture only','published_at':now.isoformat()},
                 {'name':'Unrecognized custom source','url':'https://example.invalid/story','published_at':now.isoformat()},
                 {'name':'BBC World','url':'https://example.invalid/other','published_at':now.isoformat()},
                 {'name':'BBC World','url':'https://bbc.com/stale-fixture','published_at':(now-timedelta(hours=49)).isoformat()}]
        candidate={'event_id':'synthetic','event':{'id':'synthetic','sources':sources},'reason':'daily'}
        with patch.object(produce,'article_text',return_value='Synthetic fixture only') as mocked:
            rows=produce.load_evidence(candidate,now)
        self.assertEqual({r['outlet'] for r in rows},{'BBC World','The Guardian World'})
        self.assertEqual(mocked.call_count,2)
        candidate['event']['sources']=sources[:1]
        with patch.object(produce,'article_text',return_value='Synthetic fixture only'):
            with self.assertRaisesRegex(produce.Hold,'distinct publishers'): produce.load_evidence(candidate,now)
    def test_11_photo_license_and_caption(self):
        self.assertEqual(photos.rights('CC BY 4.0','https://creativecommons.org/licenses/by/4.0/')[0],'CC BY 4.0')
        self.assertIsNone(photos.rights('CC BY-NC 4.0','https://creativecommons.org/licenses/by-nc/4.0/'))
        self.assertIsNone(photos.rights('CC BY 4.0','https://example.invalid/license'))
        self.assertEqual(photos.grounded_caption('Synthetic sculpture','Synthetic sculpture fixture.jpg'),'Synthetic sculpture')
        with self.assertRaises(photos.PhotoHold): photos.grounded_caption('Invented landmark','Synthetic sculpture fixture.jpg')
    def test_12_voice_real_subprocess_boundary(self):
        runtime,approved=voice.locations()
        interpreter=runtime/'venv/bin/python'
        interpreter.parent.mkdir(parents=True);approved.mkdir(parents=True)
        (runtime/'mock-profile.json').write_text(json.dumps(voice.PROFILE))
        stub(interpreter,"""import json,os,sys,wave
from pathlib import Path
assert sys.argv[1]=='-B' and Path(sys.argv[2]).name=='server_voice.py' and sys.argv[3:]==['--worker','--threads','4']
assert os.getenv('HF_HUB_OFFLINE')=='1' and os.getenv('TRANSFORMERS_OFFLINE')=='1'
assert os.getenv('HF_HOME')==str(Path.cwd()/'cache/huggingface')
assert 'OPENAI_API_KEY' not in os.environ and 'ASG_YOUTUBE_TOKEN' not in os.environ
data=json.load(sys.stdin)
assert len(data['texts'])==len(data['paths'])==2
for p in data['paths']:
    target=Path(p)
    assert target.parent.exists()
    with wave.open(str(target),'wb') as w:
        w.setparams((1,2,24000,0,'NONE','not compressed'))
        w.writeframes(b'\\x00\\x01'*24000)
print((Path.cwd()/'mock-profile.json').read_text())
""")
        outputs=[SCRATCH/'beat-one.wav',SCRATCH/'beat-two.wav']
        result=voice.synthesize_batch(['Synthetic phrase one','Synthetic phrase two'],outputs)
        self.assertTrue(voice.matches_profile(result))
        for out in outputs:
            with wave.open(str(out),'rb') as audio:
                self.assertEqual((audio.getframerate(),audio.getnchannels(),audio.getsampwidth(),audio.getnframes()),(24000,1,2,24000))
        profile=dict(voice.PROFILE);profile['reference_sha256']='wrong-fixture'
        (runtime/'mock-profile.json').write_text(json.dumps(profile))
        with self.assertRaisesRegex(RuntimeError,'Unexpected narrator identity'):
            voice.synthesize_batch(['Synthetic phrase one','Synthetic phrase two'],outputs)
    def test_13_voice_invalid_paths_fail(self):
        with self.assertRaises(ValueError): voice.validated_request(['one','two'],[SCRATCH/'one.wav',SCRATCH/'one.wav'])
        with self.assertRaises(ValueError): voice.validated_request([''],[SCRATCH/'empty.wav'])
        with self.assertRaises(ValueError): voice.validated_request(['one'],[SCRATCH/'not-wav.mp3'])
if __name__=='__main__':
    print('Synthetic scratch only:', SCRATCH)
    unittest.main(verbosity=2)
