"""Offline editor boundary, source relevance, and article attribution regression tests."""
import json
import os
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
interfaces = {line.split(':', 1)[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:] if ':' in line}
if interfaces != {'lo'} or any(line.split()[1] == '00000000' for line in Path('/proc/net/route').read_text().splitlines()[1:]):
    raise SystemExit('Refusing to run without isolated network namespace.')
sys.path.insert(0, str(ROOT / 'source'))
import server_produce as p


def events():
    return [
        {'type': 'thread.started', 'thread_id': 'synthetic-thread'},
        {'type': 'turn.started'},
        {'type': 'item.completed', 'item': {'id': 'i0', 'type': 'reasoning', 'text': 'Synthetic reasoning.'}},
        {'type': 'item.completed', 'item': {'id': 'i1', 'type': 'agent_message', 'text': '{"fixture":"success"}'}},
        {'type': 'turn.completed', 'usage': {'input_tokens': 2, 'cached_input_tokens': 0, 'output_tokens': 2}},
    ]


def call(events_, response=None):
    def subprocess_stub(cmd, **kwargs):
        Path(cmd[cmd.index('-o') + 1]).write_text(json.dumps({'fixture': 'success'} if response is None else response))
        return SimpleNamespace(returncode=0, stdout='\n'.join(json.dumps(e) for e in events_), stderr='')
    with patch.dict(os.environ, {'ATH_EDITOR_ENABLED':'1'}), patch.object(p.subprocess, 'run', subprocess_stub):
        return p.editor('synthetic test', {}, p.obj(fixture=p.STRING))


def fixtures():
    excerpt = 'The fictional city council approved a budget of $1,000 on Monday.'
    evidence = [{'id': 'S1', 'publisher': 'source-a', 'outlet': 'BBC World', 'url': 'https://bbc.com/a',
                 'title': excerpt, 'summary': '', 'article': excerpt},
                {'id': 'S2', 'publisher': 'source-b', 'outlet': 'The Guardian World', 'url': 'https://theguardian.com/b',
                 'title': excerpt, 'summary': '', 'article': excerpt}]
    beat = {'heading': 'Council budget', 'narration': 'The city council approved a fictional $1000 budget.',
            'support': [{'source': r['id'], 'excerpt': excerpt} for r in evidence]}
    draft = {'sufficient': True, 'title': 'City council approves budget', 'beats': [deepcopy(beat) for _ in range(8)]}
    return draft, evidence


class EditorialSafety(unittest.TestCase):
    def test_00_editor_disabled_by_default(self):
        with patch.dict(os.environ, {'ATH_EDITOR_ENABLED':'0'}), patch.object(p.subprocess, 'run', side_effect=AssertionError('subprocess forbidden')):
            with self.assertRaises(p.EditorialUnavailable): p.editor('synthetic',{},p.obj(fixture=p.STRING))
    def test_01_valid_event_lifecycle(self):
        self.assertEqual(call(events()), {'fixture': 'success'})

    def test_02_unknown_top_level_event(self):
        seq = events()
        seq.insert(2, {'type': 'unknown_tool_event'})
        with self.assertRaises(p.EditorialUnavailable): call(seq)

    def test_03_failed_or_missing_turn(self):
        for seq in (events()[:-1], events()[:-1] + [{'type': 'turn.failed', 'error': {'message': 'synthetic'}}], []):
            with self.subTest(seq=seq), self.assertRaises(p.EditorialUnavailable): call(seq)

    def test_04_explicit_error_and_tool(self):
        for event in ({'type': 'error', 'message': 'synthetic'}, {'type': 'item.completed', 'item': {'id': 'tool', 'type': 'command_execution'}}):
            seq = events();seq.insert(2, event)
            with self.subTest(event=event), self.assertRaises(p.EditorialUnavailable): call(seq)

    def test_05_out_of_order_or_unfinished(self):
        for seq in ([events()[0], *events()[2:]], events()[:2] + [
            {'type': 'item.started', 'item': {'id': 'pending', 'type': 'reasoning', 'text': ''}}, *events()[2:]],
            events() + [{'type': 'turn.started'}]):
            with self.subTest(seq=seq), self.assertRaises(p.EditorialUnavailable): call(seq)

    def test_06_output_schema_mismatch(self):
        for response in ({'fixture': True}, {'fixture':'success','unexpected':'x'}, []):
            with self.subTest(response=response), self.assertRaises(p.EditorialUnavailable): call(events(), response)

    def test_07_grounded_text_and_numeric_format(self):
        draft, evidence = fixtures()
        self.assertEqual(p.validate_draft(draft,evidence)['title'], draft['title'])

    def test_08_unrelated_exact_excerpt(self):
        draft, evidence = fixtures()
        draft['beats'][0]['narration'] = 'A volcano destroyed the nearby village yesterday.'
        with self.assertRaises(p.Hold): p.validate_draft(draft, evidence)

    def test_09_padded_unrelated_excerpt(self):
        draft, evidence = fixtures()
        draft['beats'][0]['narration'] = 'The city council budget caused an elephant migration yesterday.'
        with self.assertRaises(p.Hold): p.validate_draft(draft, evidence)

    def test_10_invented_numeric_claim(self):
        draft, evidence = fixtures()
        draft['beats'][0]['narration'] = 'The city council approved a fictional $9000 budget.'
        with self.assertRaises(p.Hold): p.validate_draft(draft, evidence)

    def test_11_unrelated_title_or_heading(self):
        draft, evidence = fixtures()
        draft['title'] = 'Volcano destroys nearby village'
        with self.assertRaises(p.Hold): p.validate_draft(draft, evidence)
        draft, evidence = fixtures()
        draft['beats'][1]['heading'] = 'Volcano disaster'
        with self.assertRaises(p.Hold): p.validate_draft(draft, evidence)

    def test_12_every_cited_article_publicly_linked(self):
        _, evidence = fixtures()
        evidence.append({**evidence[0], 'id':'S3', 'url':'https://bbc.com/a-distinct-story'})
        description = p.source_description('Synthetic narrative', evidence, [])
        self.assertIn('https://bbc.com/a-distinct-story', description)
        self.assertIn('https://bbc.com/a', description)
        self.assertIn('https://theguardian.com/b', description)

    def test_13_citations_overflow_fails_instead_of_omitting(self):
        _, evidence = fixtures()
        evidence.append({**evidence[0], 'id':'S3', 'url':'https://bbc.com/' + 'a'*5000})
        with self.assertRaises(p.Hold): p.source_description('Synthetic narrative', evidence, [])

    def test_14_review_requires_per_beat_support_mapping(self):
        draft, evidence = fixtures()
        review = {key:True for key in ('approved','factual','timely','original','safe','every_claim_supported','material_breaking_change')}
        review.update(reason='Synthetic review.',breaking_assessment='',title_source_ids=['S1','S2'],
                      beat_checks=[{'beat':i,'approved':True,'source_ids':['S1','S2'],'reason':'Synthetic specific review.'} for i in range(1,9)])
        p.validate_review(review, draft, evidence)
        for mutation in ('missing_beat','wrong_source','not_approved','blank_reason','title_missing','title_unknown'):
            candidate=deepcopy(review)
            if mutation=='missing_beat': candidate['beat_checks'].pop()
            elif mutation=='wrong_source':candidate['beat_checks'][0]['source_ids']=['S1','S9']
            elif mutation=='not_approved':candidate['beat_checks'][0]['approved']=False
            elif mutation=='blank_reason':candidate['beat_checks'][0]['reason']=''
            elif mutation=='title_missing':candidate['title_source_ids']=['S1']
            else:candidate['title_source_ids']=['S1','S9']
            with self.subTest(mutation=mutation), self.assertRaises(p.Hold):p.validate_review(candidate,draft,evidence)


    def test_15_invented_weekday_fails_even_with_overlap(self):
        draft,evidence=fixtures()
        draft['beats'][0]['narration']='The fictional city council approved a budget on Tuesday.'
        with self.assertRaises(p.Hold): p.validate_draft(draft,evidence)

    def test_16_duplicate_or_nonfinite_json_rejected(self):
        for raw in ('{"type":"tool_event","type":"turn.started"}','{"usage":{"input_tokens": NaN}}'):
            with self.subTest(raw=raw), self.assertRaises(p.EditorialUnavailable):
                p.validate_editor_events(raw)

    def test_18_disabled_produce_holds_before_evidence_fetch(self):
        with tempfile.TemporaryDirectory() as directory:
            job=Path(directory)
            (job/'candidate.json').write_text('{}')
            (job/'qc.json').write_text('synthetic-existing-qc')
            with patch.dict(os.environ,{'ATH_EDITOR_ENABLED':'0'}), patch.object(p,'load_evidence',side_effect=AssertionError('article fetch forbidden')):
                with self.assertRaises(p.EditorialUnavailable):p.produce(job)
            self.assertEqual((job/'qc.json').read_text(),'synthetic-existing-qc')

    def test_19_disabled_article_helper_holds_before_http(self):
        with patch.dict(os.environ,{'ATH_EDITOR_ENABLED':'0'}), patch.object(p,'build_opener',side_effect=AssertionError('HTTP forbidden')):
            with self.assertRaises(p.EditorialUnavailable):p.article_text('https://bbc.com/fixture',('bbc.com',))

    def test_17_duplicate_article_url_fails(self):
        _, evidence=fixtures()
        evidence.append({**evidence[0],'id':'S3'})
        with self.assertRaises(p.Hold):p.source_description('Synthetic narrative',evidence,[])


if __name__=='__main__':
    unittest.main(verbosity=2)

