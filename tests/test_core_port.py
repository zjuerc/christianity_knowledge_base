"""Regression tests for the public KB lookup and maintenance commands."""
import csv
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kb_common as common
import search_kb as search
import source_faithful_kb as kb

write = common.write_json
rows = common.iter_jsonl


def jsonl(path,records):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in records),encoding='utf-8')


def evidence(eid,sid,text,role='body',page=1,author='Augustine of Hippo',heading='Chapter One'):
    return {'evidence_id':eid,'source_id':sid,'reader_text':text,'verbatim_text':text,
            'work_attributed_author':author,'mentioned_authors':['John Calvin'] if role=='body' else [],
            'text_role':role,'retrieval_layer':'archival' if role=='footnote' else 'primary',
            'page_number':page,'page_start':page,'page_end':page,'char_start':0,'char_end':len(text),
            'active_heading':heading,'outline_path':heading,'source_spans':[{'page_number':page,'reader_char_start':0,'reader_char_end':len(text)}]}


class CorePortTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)

    def test_manifest_source_shards_and_path_escape(self):
        jsonl(self.root/'old.jsonl',[{'source_id':'OLD'}]);jsonl(self.root/'second.jsonl',[{'source_id':'SECOND'}])
        write(self.root/'christian_kb_manifest.json',{'files':{'source_registry':['old.jsonl','second.jsonl']}})
        self.assertEqual([r['source_id'] for r in common.source_registry_rows(self.root)],['OLD','SECOND'])
        write(self.root/'christian_kb_manifest.json',{'files':{'source_registry':['../outside.jsonl']}})
        with self.assertRaises(ValueError):list(common.source_registry_rows(self.root))

    def test_source_csv_shards_and_single_file_fallback(self):
        for name, source_id in [('christian_kb_sources.csv', 'S1'), ('more.csv', 'S2')]:
            with (self.root / name).open('w', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fieldnames=['source_id', 'display_title'])
                writer.writeheader()
                writer.writerow({'source_id': source_id, 'display_title': source_id})
        with patch.object(search, 'KB_DIR', self.root):
            self.assertEqual(set(search.load_sources({'files': {'sources': ['christian_kb_sources.csv', 'more.csv']}})), {'S1', 'S2'})
            self.assertEqual(set(search.load_sources({'files': {}})), {'S1'})

    def test_crossbook_scripture_uses_the_canonical_key_and_actual_occurrence(self):
        manifest, sources = self.cross_fixture()
        canonical = 'Romans 5:1'
        aggregate = next(rows(self.root / 'cross.jsonl'))
        aggregate.update(shared_value=canonical, link_basis='shared_explicit_scripture_reference')
        jsonl(self.root / 'cross.jsonl', [aggregate])
        locations = []
        for item in rows(self.root / 'terms.jsonl'):
            item.pop('lookup_form')
            item['canonical_or_unresolved_key'] = canonical
            item['printed_forms'] = {'Rom. 5:1': 2}
            locations.append(item)
        jsonl(self.root / 'scripture.jsonl', locations)
        manifest['files']['scripture_concordance'] = ['scripture.jsonl']
        args = self.args()
        args.term = None
        args.scripture = canonical
        with patch.object(search, 'KB_DIR', self.root):
            matches = search.search_crossbook(manifest, sources, args, None)
        self.assertEqual({row['evidence_id'] for row in matches}, {'B1B', 'L1B'})
        self.assertTrue(all(row['match_value'] == canonical and row['occurrence_count'] == 2 for row in matches))

    def cross_fixture(self):
        notes=[];body=[];concordances=[];summaries=[]
        sources={}
        for sid,author in [('B1','Augustine of Hippo'),('L1','Martin Luther')]:
            n=evidence(sid+'N',sid,'grace in an early note','footnote',1,author)
            b=evidence(sid+'B',sid,'grace in the main argument','body',2,author)
            notes.append(n);body.append(b)
            concordances.append({'source_id':sid,'lookup_form':'grace','occurrence_count':2,'evidence_locations':[
                {'evidence_id':r['evidence_id'],'page_number':r['page_number'],'first_char_start':0,'occurrence_count':1,
                 'text_role':r['text_role'],'retrieval_layer':r['retrieval_layer']} for r in [n,b]]})
            summaries.append({'source_id':sid,'work_attributed_author':author,'mentioned_authors':[],
                              'evidence_id':n['evidence_id'],'page_number':1,'text_role':'footnote',
                              'retrieval_layer':'archival','evidence_text':n['reader_text'],'occurrence_count':2})
            sources[sid]={'display_title':sid,'pdf_file':sid+'.pdf'}
        aggregate={'crossbook_id':'CROSS_TERM_GRACE','link_basis':'shared_literal_term','shared_value':'grace',
                   'source_count':2,'occurrence_count':4,'source_evidence':summaries,'interpretive_conclusion':None}
        jsonl(self.root/'notes.jsonl',notes);jsonl(self.root/'body.jsonl',body)
        jsonl(self.root/'terms.jsonl',concordances);jsonl(self.root/'cross.jsonl',[aggregate])
        return {'files':{'core_primary_evidence':['body.jsonl'],'extended_evidence':[], 'archival_evidence':['notes.jsonl'],
                         'term_concordance':['terms.jsonl'],'crossbook_evidence':['cross.jsonl'],'sections':[]}},sources

    def args(self,extra=()):
        a=search.build_parser().parse_args(['--term','grace','--crossbook',*extra])
        for key in ('term','scripture','source','author','mentioned_author','section'):
            if isinstance(getattr(a,key),list):setattr(a,key,' '.join(getattr(a,key)))
        return a

    def test_crossbook_filters_use_actual_occurrences_not_first_footnote(self):
        manifest,sources=self.cross_fixture()
        with patch.object(search,'KB_DIR',self.root):
            r=search.search_crossbook(manifest,sources,self.args(),None)
            self.assertEqual({x['evidence_id'] for x in r},{'B1B','L1B'})
            self.assertTrue(all(x['page_number']==2 and x['text_role']=='body' for x in r))
            self.assertTrue(all(x['occurrence_count']==2 and x['crossbook_occurrence_count']==4 for x in r))
            notes=search.search_crossbook(manifest,sources,self.args(['--role','footnote']),None)
            self.assertEqual({x['evidence_id'] for x in notes},{'B1N','L1N'})
            mentioned=search.search_crossbook(manifest,sources,self.args(['--mentioned-author','John Calvin']),None)
            self.assertEqual(len(mentioned),2)
            section=search.search_crossbook(manifest,sources,self.args(['--section','Chapter One']),None)
            self.assertEqual(len(section),2)

    def test_crossbook_multi_author_source_filter_and_missing_counterparty(self):
        manifest,sources=self.cross_fixture()
        with patch.object(search,'KB_DIR',self.root):
            a=self.args(['--authors','Augustine of Hippo','Martin Luther'])
            result=search.search_crossbook(manifest,sources,a,{'B1'})
            self.assertEqual([r['source_id'] for r in result],['B1'])
            a.authors=['Augustine of Hippo','Unknown Author'];self.assertEqual(search.search_crossbook(manifest,sources,a,None),[])
            a=self.args();a.layer='extended';self.assertEqual(search.search_crossbook(manifest,sources,a,None),[])

    def test_crossbook_author_pair_can_restrict_display_to_one_authors_section(self):
        manifest,sources=self.cross_fixture()
        body=list(rows(self.root/'body.jsonl'));body[1]['active_heading']=body[1]['outline_path']='A Different Chapter'
        jsonl(self.root/'body.jsonl',body)
        with patch.object(search,'KB_DIR',self.root):
            a=self.args(['--authors','Augustine of Hippo','Martin Luther','--section','Chapter One'])
            result=search.search_crossbook(manifest,sources,a,{'B1'})
        self.assertEqual([r['source_id'] for r in result],['B1'])

    def test_crossbook_multiple_mentions_can_be_in_later_occurrences(self):
        manifest,sources=self.cross_fixture()
        body=list(rows(self.root/'body.jsonl'));later=evidence('B1L','B1','grace in another passage',page=3)
        later['mentioned_authors']=['Augustine of Hippo'];body.append(later);jsonl(self.root/'body.jsonl',body)
        concordances=list(rows(self.root/'terms.jsonl'))
        concordances[0]['evidence_locations'].append({'evidence_id':'B1L','page_number':3,'first_char_start':0,'occurrence_count':1,'text_role':'body','retrieval_layer':'primary'})
        concordances[0]['occurrence_count']=3;jsonl(self.root/'terms.jsonl',concordances)
        with patch.object(search,'KB_DIR',self.root):
            a=self.args(['--mentioned-authors','John Calvin','Augustine of Hippo'])
            result=search.search_crossbook(manifest,sources,a,None)
        self.assertEqual({r['source_id'] for r in result},{'B1','L1'})

    def test_source_resolution_exact_ambiguous_and_unknown(self):
        sources={'B1':{'display_title':'Volume One','pdf_file':'raw_documents/Augustine of Hippo/one .pdf'},
                 'B2':{'display_title':'Volume Two','pdf_file':'two.pdf'}}
        self.assertEqual(search.resolve_source_ids('raw_documents/Augustine of Hippo/one .pdf',sources),{'B1'})
        with patch('sys.stderr',new=io.StringIO()):
            with self.assertRaises(SystemExit):search.resolve_source_ids('Volume',sources)
            with self.assertRaises(SystemExit):search.resolve_source_ids('absent',sources)

    def test_maintenance_preflight_before_registry_or_package_writes(self):
        with patch.object(kb,'CACHE_DIR',self.root/'cache'),patch.object(kb,'source_paths',return_value=[self.root/'missing.pdf']), \
             patch.object(kb.legacy,'source_id_for',return_value='MISSING'),patch.object(kb,'save_package') as save, \
             patch.object(kb,'write_jsonl') as write_registry:
            for action in [kb.reindex_term_packages_and_reassemble,kb.compact_existing_packages_and_reassemble,
                           kb.refresh_attribution_packages_and_reassemble,kb.initialize_term_registry_from_packages,
                           lambda:kb.register_source_attested_terms(['new printed form'])]:
                with self.assertRaisesRegex(RuntimeError,'complete validated source-audit caches'):action()
            save.assert_not_called();write_registry.assert_not_called()

    def test_complete_cache_preflight_and_invalid_cache(self):
        with patch.object(kb,'CACHE_DIR',self.root/'cache'):
            paths=kb.package_paths('B1');paths['base'].mkdir(parents=True)
            for name,path in paths.items():
                if name!='base':path.write_text('{}' if path.suffix=='.json' else '',encoding='utf-8')
            write(paths['validation'],{'status':'pass'});kb.require_cached_packages(['B1'])
            write(paths['validation'],{'status':'fail'})
            with self.assertRaisesRegex(RuntimeError,'invalid: B1'):kb.require_cached_packages(['B1'])

    def test_maintenance_does_not_reassemble_a_partial_or_empty_corpus(self):
        write(self.root / 'christian_kb_manifest.json', {'files': {'source_registry': ['sources.jsonl']}})
        jsonl(self.root / 'sources.jsonl', [{'source_id': 'MISSING', 'registry_status': 'active'}])
        with patch.object(kb, 'OUT_DIR', self.root), patch.object(kb, 'source_paths', return_value=[]), \
                patch.object(kb, 'assemble_bundle') as assemble:
            with self.assertRaisesRegex(RuntimeError, 'no active sources'):
                kb.compact_existing_packages_and_reassemble()
            assemble.assert_not_called()
        with patch.object(kb, 'OUT_DIR', self.root), patch.object(kb, 'source_paths', return_value=[self.root / 'other.pdf']), \
                patch.object(kb, 'require_cached_packages'), patch.object(kb, 'assemble_bundle') as assemble:
            with self.assertRaisesRegex(RuntimeError, 'missing installed originals'):
                kb.refresh_attribution_packages_and_reassemble()
            assemble.assert_not_called()

    def test_coverage_uses_reader_text_not_raw_ocr_offsets(self):
        import term_tools
        sid='B1';r=evidence('B1E',sid,'grace with H₂O and x²')
        package={'validation':{'status':'pass'},'source':{'source_id':sid,'pdf_file':'b.pdf','display_title':'B'},
                 'pages':[{'page_number':1,'original_text':'![text](0,0,1000,1000) WRONG RAW SLICE'}],
                 'evidence':[r]}
        seen=[]
        real=term_tools.registered_term_hits
        def capture(text):seen.append(text);return real(text)
        with patch.object(term_tools,'coverage_active_source_ids',return_value=[sid]),patch.object(kb,'require_cached_packages'), \
             patch.object(kb,'load_package',return_value=package),patch.object(term_tools,'registered_term_hits',side_effect=capture):
            term_tools.discover_coverage(self.root/'coverage',candidate_scope='headings',min_occurrences=1,min_sources=1)
        self.assertEqual(seen,[r['reader_text']])
