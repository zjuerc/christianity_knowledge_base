"""Test published OCR bundle intake in an isolated synthetic KB."""
import copy
import base64
from contextlib import redirect_stdout
import io
import zipfile
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import source_faithful_kb as kb
import ocr_input

import build_release
import search_kb

RAW = "A doctrine of grace."


class OCRInputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw_root = self.root/'raw_documents'
        self.collection = self.raw_root/'Test Books'
        self.collection.mkdir(parents=True)
        self.managed = self.root/'kb/_ocr_inputs'
        self.isolated()

    def source(self, name='page.png'):
        path = self.collection/name
        if path.suffix == '.pdf':
            import pymupdf
            with pymupdf.open() as doc:
                for text in ('Embedded text to override.', 'Uncovered doctrine of grace remains embedded.'):
                    page = doc.new_page()
                    page.insert_text((72,100),text)
                doc.save(path)
        else:
            path.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j2nQAAAAASUVORK5CYII='))
        return path

    def page(self, raw, number=1, kind='image', extra_roles=True):
        blocks = [
            {'block_number': 1, 'text_role': 'body', 'text': raw},
            {'block_number': 2, 'text_role': 'footnote', 'text': '17 Teaching.'},
            {'block_number': 3, 'text_role': 'printed_page_number', 'text': '9'},
        ]
        if not extra_roles:
            blocks = blocks[:1]
        locator = number if kind == 'pdf' else None
        return {'page_number': number, 'pdf_page_number': locator, 'source_format': kind,
                'native_locator': {'kind': kind, 'page': locator}, 'original_text': raw,
                'reader_text': raw, 'footnote_text': '17 Teaching.' if extra_roles else '', 'review_flags': [],
                'footnote_refs': [{'marker': 'en17', 'note_text': 'Teaching.'}] if extra_roles else [], 'blocks': blocks,
                'ocr_provenance': {'raw_sha256': ocr_input.digest(raw.encode('utf-8')),
                                   'human_verified': False, 'model': {'alias': 'fixture'}}}

    def export(self, source=None, number=1, raw=RAW, name='run', extra_roles=True):
        source = source or self.source()
        folder = self.root / name / 'kb_builder'
        folder.mkdir(parents=True)
        kind = 'pdf' if source.suffix == '.pdf' else 'image'
        pages = folder / 'pages.jsonl'
        kb.write_jsonl(pages, [self.page(raw, number, kind, extra_roles)])
        manifest = folder / 'manifest.json'
        kb.write_json(manifest, {
            'schema': ocr_input.SCHEMA, 'version': 1, 'pages_file': pages.name,
            'pages_sha256': ocr_input.file_hash(pages), 'exported_pages': 1,
            'document': {'source_format': kind, 'source_name': source.name,
                         'source_sha256': ocr_input.file_hash(source), 'page_count': 2 if kind == 'pdf' else 1,
                         'corpus_relative_path': source.relative_to(self.raw_root).as_posix()},
        })
        return manifest

    def isolated(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        out = self.root/'kb'
        out.mkdir(exist_ok=True)
        for module, name, value in ((kb,'OUT_DIR',out),(kb,'CACHE_DIR',out/'_source_cache'),
                                    (kb,'TERM_REGISTRY_SOURCE_PATH',out/kb.TERM_REGISTRY_FILENAME),
                                    (kb,'portable_path',lambda path: Path(path).resolve().relative_to(self.root).as_posix()),
                                    (kb.legacy,'OUT_DIR',out),(kb.legacy,'CACHE_DIR',out/'_source_cache'),
                                    (kb.legacy,'WORKSPACE',self.root),(kb,'WORKSPACE',self.root),
                                    (kb.legacy,'RAW_DOCUMENTS_DIR',self.raw_root)):
            stack.enter_context(patch.object(module,name,value))
        return out

    def test_partial_pdf_uses_ocr_and_embedded_page_and_valid_offsets(self):
        source=self.source('book.pdf');manifest=self.export(source)
        path,bundle=ocr_input.read_bundle(manifest,self.raw_root)
        self.isolated()
        package=kb.process_pdf(path,ocr_pages={p['page_number']:p for p in bundle['pages']})
        self.assertEqual(package['validation']['status'],'pass',package['validation'])
        first,second=package['pages']
        self.assertTrue(first['ocr_used']);self.assertFalse(second['ocr_used'])
        self.assertNotIn('Embedded text to override',first['reader_text'])
        self.assertIn('Uncovered doctrine',second['reader_text'])
        self.assertEqual(first['footnote_refs'][0]['marker'],'en17')
        self.assertEqual(first['printed_page_number'],'9')
        bodies=[row for row in package['evidence'] if row['text_role']=='body']
        spans=[span for row in bodies for span in row['source_spans']]
        self.assertEqual(len(spans),2)
        self.assertIsNotNone(spans[0]['ocr_provenance'])
        self.assertIsNone(spans[1]['ocr_provenance'])
        self.assertIn('ocr_or_mixed',bodies[0]['text_status'])
        self.assertEqual(package['source']['ocr_page_count'],1)

    def test_merged_body_evidence_keeps_per_page_ocr_provenance(self):
        source=self.source('book.pdf')
        manifest=self.export(source,raw='A doctrine of grace.',extra_roles=False)
        _,bundle=ocr_input.read_bundle(manifest,self.raw_root)
        package=kb.process_pdf(source,ocr_pages={1:bundle['pages'][0]})
        body=next(row for row in package['evidence'] if row['text_role']=='body')
        self.assertEqual(package['validation']['status'],'pass')
        self.assertEqual(len(body['source_spans']),2)
        self.assertIsNotNone(body['source_spans'][0]['ocr_provenance'])
        self.assertIsNone(body['source_spans'][1]['ocr_provenance'])

    def test_image_package_bundle_pagination_and_kb_cli(self):
        source=self.source();manifest=self.export(source)
        inputs=ocr_input.prepare_inputs([manifest],self.raw_root,self.managed,persist=True)
        out=self.isolated()
        self.assertIn(source,kb.source_paths())
        package=kb.process_pdf(source,ocr_pages={1:inputs[source]['pages'][0]})
        self.assertEqual(package['validation']['status'],'pass',package['validation'])
        source_id=package['source']['source_id']
        self.assertTrue(source_id.startswith('IMAGE_'))
        self.assertIsNone(package['pages'][0]['pdf_page_number'])
        self.assertIsNone(package['evidence'][0]['pdf_page_number'])
        self.assertEqual(package['evidence'][0]['native_locator']['kind'],'image')
        kb.save_package(package,kb.source_signature(source,inputs[source]))
        with patch.object(kb.legacy,'AUTHOR_REGISTRY_PATH',Path(__file__).resolve().parents[1]/'author_registry.json'):
            assembled=kb.assemble_bundle([source_id])
        registry=list(kb.iter_jsonl(out/'christian_kb_source_registry.jsonl'))
        self.assertEqual(registry[0]['source_format'],'image')
        self.assertEqual(kb.page_locations.active_sources(out,assembled),[])
        self.assertFalse(assembled['source_policy']['supplied_pdfs_only'])
        self.assertEqual(assembled['source_policy']['machine_ocr_pages'],1)
        with patch.object(search_kb, 'KB_DIR', out), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(search_kb.main(['--term', 'grace', '--layer', 'all', '--limit', '1', '--jsonl']), 0)
        row = json.loads(output.getvalue())
        self.assertEqual(row['source_format'], 'image')
        self.assertEqual(row['native_locator'], {'kind': 'image', 'file': 'raw_documents/Test Books/page.png'})
        self.assertIsNone(row['pdf_page_number'])
        self.assertEqual(row['page_locations'], [])
        self.assertTrue(kb.page_locations.format_page_locations(row).startswith('Image source: '))

    def test_remembered_import_survives_deleted_run_folder(self):
        source=self.source();manifest=self.export(source)
        inputs=ocr_input.prepare_inputs([manifest],self.raw_root,self.managed,persist=True)
        signature=kb.source_signature(source,inputs[source])
        shutil.rmtree(manifest.parent.parent)
        loaded=ocr_input.load_registered(self.raw_root,self.managed)
        self.assertEqual(loaded,inputs)
        self.assertEqual(signature,kb.source_signature(source,loaded[source]))

    def test_check_does_not_write_managed_data(self):
        manifest=self.export()
        self.assertEqual(len(ocr_input.prepare_inputs([manifest],self.raw_root,self.managed)),1)
        self.assertFalse(self.managed.exists())

    def test_tampered_bundle_rejected(self):
        manifest=self.export()
        manifest.with_name('pages.jsonl').write_text('{}\n',encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'fingerprint'):ocr_input.read_bundle(manifest,self.raw_root)

    def put_private_metadata_in_export(self, manifest):
        private = r'Z:\PrivateProfile\local-workbench'
        meta = kb.read_json(manifest)
        meta['document']['original_path'] = private
        pages_path = manifest.with_name('pages.jsonl')
        page = next(kb.iter_jsonl(pages_path))
        page['work_folder'] = private
        page['blocks'][0]['diagnostic_path'] = private
        page['ocr_provenance']['model']['path'] = private
        page['ocr_provenance']['confidence_summary'] = {'content_tokens': 4, 'trace': private}
        kb.write_jsonl(pages_path, [page])
        meta['pages_sha256'] = ocr_input.file_hash(pages_path)
        kb.write_json(manifest, meta)

    def test_local_path_in_retained_metadata_is_rejected_before_writes(self):
        manifest = self.export()
        meta = kb.read_json(manifest)
        page_path = manifest.with_name('pages.jsonl')
        page = next(kb.iter_jsonl(page_path))
        page['ocr_provenance']['model']['alias'] = r'Z:\PrivateProfile\model'
        kb.write_jsonl(page_path, [page])
        meta['pages_sha256'] = ocr_input.file_hash(page_path)
        kb.write_json(manifest, meta)
        with self.assertRaisesRegex(ValueError, 'local path in metadata'):
            ocr_input.prepare_inputs([manifest], self.raw_root, self.managed, persist=True)
        self.assertFalse(self.managed.exists())

    def test_raw_hash_and_role_text_validation(self):
        page=self.page(RAW)
        document={'source_format':'image','page_count':1}
        bad=copy.deepcopy(page);bad['original_text']='changed'
        with self.assertRaisesRegex(ValueError,'raw text fingerprint'):ocr_input.validate_pages(document,[bad])
        bad=copy.deepcopy(page);bad['reader_text']='changed'
        with self.assertRaisesRegex(ValueError,'disagree'):ocr_input.validate_pages(document,[bad])
        with self.assertRaisesRegex(ValueError,'duplicate'):ocr_input.validate_pages(document,[page,page])

    def test_changed_source_is_rejected_and_can_be_explicitly_reimported(self):
        source=self.source();manifest=self.export(source)
        ocr_input.prepare_inputs([manifest],self.raw_root,self.managed,persist=True)
        source.write_bytes(source.read_bytes()+b'changed')
        with self.assertRaises(ValueError):ocr_input.load_registered(self.raw_root,self.managed)
        fresh=self.export(source,raw=RAW.replace('grace','mercy'),name='new_run')
        inputs=ocr_input.prepare_inputs([fresh],self.raw_root,self.managed,persist=True)
        self.assertIn('mercy',inputs[source]['pages'][0]['reader_text'])

    def test_duplicate_incoming_pages_rejected_before_write(self):
        manifest=self.export()
        with self.assertRaisesRegex(ValueError,'Overlapping'):
            ocr_input.prepare_inputs([manifest,manifest],self.raw_root,self.managed,persist=True)
        self.assertFalse(self.managed.exists())

    def test_incremental_pdf_import_and_signature_invalidation(self):
        source=self.source('book.pdf')
        first=self.export(source,number=1)
        old=ocr_input.prepare_inputs([first],self.raw_root,self.managed,persist=True)[source]
        second=self.export(source,number=2,name='second')
        new=ocr_input.prepare_inputs([second],self.raw_root,self.managed,persist=True)[source]
        self.assertEqual([p['page_number'] for p in new['pages']],[1,2])
        self.assertNotEqual(kb.source_signature(source,old),kb.source_signature(source,new))
        self.assertEqual(set(kb.source_signature(source)),{'pdf_file','size_bytes','pdf_sha256'})

    def test_managed_tampering_rejected(self):
        manifest=self.export()
        ocr_input.prepare_inputs([manifest],self.raw_root,self.managed,persist=True)
        record=json.loads((self.managed/'registry.json').read_text())['inputs'][0]
        (self.managed/record['file']).write_text('{}')
        with self.assertRaisesRegex(ValueError,'fingerprint'):ocr_input.load_registered(self.raw_root,self.managed)

    def test_full_isolated_build_and_reuse_with_pdf_and_image(self):
        original_registry=copy.deepcopy(kb.REGISTERED_TERM_ROWS)
        self.addCleanup(kb.configure_term_registry,original_registry)
        pdf=self.source('book.pdf');image=self.source('page.png')
        manifests=[self.export(pdf,name='pdf_run'),self.export(image,name='image_run')]
        self.put_private_metadata_in_export(manifests[1])
        inputs=ocr_input.prepare_inputs(manifests,self.raw_root,self.managed,persist=True)
        self.assertNotIn('PrivateProfile', json.dumps(list(inputs.values())))
        self.assertEqual(inputs[image]['pages'][0]['ocr_provenance']['confidence_summary'], {'content_tokens': 4})
        manifest=kb.build()
        ids=[kb.legacy.source_id_for(path) for path in inputs]
        self.assertEqual(manifest['counts']['sources'],2)
        self.assertEqual(manifest['source_policy']['machine_ocr_pages'],2)
        validation=kb.validate_global_bundle(manifest,ids)
        self.assertEqual(validation['status'],'pass',validation)
        with patch.object(kb,'process_pdf',side_effect=AssertionError('Unexpected source reread')):
            reused=kb.build()
        self.assertEqual(reused['counts'],manifest['counts'])

        port = Path(__file__).resolve().parents[1]
        out = kb.OUT_DIR
        for filename in build_release.SUPPORT_FILES | {'search_kb.py', 'kb_common.py', 'page_locations.py'}:
            shutil.copyfile(port / filename, out / filename)
        release = build_release.build_release(out, '2026-01-01')
        with zipfile.ZipFile(out / 'release' / release['archive_file']) as bundle:
            self.assertIn(b'PDF pages and standalone images', bundle.read(build_release.RELEASE_README))
            for member in bundle.namelist():
                self.assertNotIn('_ocr_inputs', member)
                self.assertNotIn(b'PrivateProfile', bundle.read(member))


if __name__=='__main__':unittest.main()
