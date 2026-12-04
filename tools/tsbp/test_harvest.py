import unittest
from pathlib import Path
import tempfile
import shutil
import subprocess
import sys
import hashlib
from unittest import mock

from harvest import (
    apply_final_exclusions,
    article_body,
    coverage,
    key,
    merged,
    occurrences,
    preferred_index,
    romanized_article_metrics,
    spans,
    verified_custom_resolutions,
)
import json


def doc(text):
    return {"id": "test:1", "text": text,
            "metadata": {"title": "Test", "original_url": "https://example.com"}}


class ArticleExclusionTests(unittest.TestCase):
    def test_issue_exclusion_preserves_other_article_occurrences_and_original_corpus(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            corpus = root / 'corpus.jsonl'
            docs = []
            for identity, issue, text in [('omit', 388, '甲bái乙'), ('keep', 388, '丙bái丁'),
                                          ('other-issue', 389, '戊bái己')]:
                row = doc(text)
                row['id'] = identity
                row['metadata']['tags'] = [f'issue:{issue}']
                docs.append(row)
            corpus.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in docs))
            original = corpus.read_bytes()
            command = [sys.executable, str(Path(__file__).with_name('harvest.py')),
                       '--corpus', str(corpus), '--issue', '388', '--out', str(root)]
            subprocess.run(command, check=True, capture_output=True, text=True)
            before = json.loads((root / 'summary.json').read_text())
            self.assertEqual(before['baseline']['article_count'], 2)
            (root / 'excluded-articles.json').write_text('["omit"]')
            subprocess.run(command, check=True, capture_output=True, text=True)
            after = json.loads((root / 'summary.json').read_text())
            groups = json.loads((root / 'groups.json').read_text())
            self.assertEqual(after['baseline']['article_count'], 1)
            self.assertEqual(after['baseline']['source_characters'], len(docs[1]['text']))
            self.assertEqual(after['corpus_sha256'], before['corpus_sha256'])
            self.assertEqual(after['article_exclusions']['document_ids'], ['omit'])
            self.assertEqual([a['id'] for a in after['article_inventory']], ['keep'])
            self.assertEqual([row['document_id'] for group in groups for row in group['occurrences']], ['keep'])
            self.assertEqual(groups[0]['occurrences'][0]['snippet'], docs[1]['text'])
            self.assertEqual(corpus.read_bytes(), original)
            (root / 'excluded-articles.json').write_text('["other-issue"]')
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('not found in issue 388', result.stderr)
            self.assertEqual(json.loads((root / 'summary.json').read_text()), after)

    def test_chrome_stripping_and_all_poj_and_all_tl_metrics(self):
        raw = (
            '作者：測試\n'
            '編註：說明\n'
            '文化部公布新計畫，kap台灣文學館合作。\n'
            '圖片來自檔案庫。\n'
            '翻譯真用心。\n'
            '#台羅會交流道 專欄，本文使用傳統白話字。\n'
            '#台灣羅馬字協會\n簡介：測試\n'
            '◎逐個月贊助本會\n'
            '#台文通訊BONG報 388期\n'
            '歡迎捐款贊助 #李江却台語文教基金會'
        )
        body = article_body(raw)
        self.assertEqual(
            body,
            '文化部公布新計畫，kap台灣文學館合作。\n圖片來自檔案庫。\n翻譯真用心。',
        )

        poj_diacritic = (
            '《A-pah》/陳俐雯\n\n'
            'Thiaⁿ-kóng múi 1 ê gín-á lóng ū un-loán ê ka-têng kap hó pêng-iú.\n\n'
            '#台文通訊BONG報 381期，2025年12月出刊。\n'
            '歡迎捐款贊助 李江却台語文教基金會'
        )
        poj_numeric = 'Chit8 e5 sin1-bun5 beh kong2 Tai5-oan5 e5 tai7-chi3 kap sin1 koa1-si1.'
        tl_diacritic = (
            '大跤pôo江某\n作者：陳明仁\n\n'
            'Ka-tsài ū lí ê ài, tshin-tshiūnn tsi̍t tsūn tshun-thinn ê hong khin-khin tshue.\n\n'
            '#做伙來唸詩 專欄，本文使用教育部推薦漢字kap台羅。\n'
            '#台文通訊BONG報 386期，2026年5月出刊。'
        )
        tl_numeric = 'Tsit8 e5 goo7-tsap8 hong1-hiang3 e5 Tai5-lo5 bun5-tsiunn1 lian5-sua3.'

        for sample in (poj_diacritic, poj_numeric, tl_diacritic, tl_numeric):
            m = romanized_article_metrics(sample)
            self.assertTrue(m['all_romanized'], msg=sample)
            self.assertFalse(m['flagged'], msg=sample)

        hanlo = '台灣文學館kap朋友做伙讀書，心情足快活，逐家lóng真用心來練習寫台文。'
        parallel = (
            '阮阿媽講過一擺故事，逐家聽了足歡喜。\n'
            'Goán a-má kóng--kòe chi̍t pái kò͘-sū, ta̍k-ke thiaⁿ liáu chiok hoaⁿ-hí.\n'
        ) * 2
        english = 'This English paragraph discusses Taiwanese literature and editorial notes without diacritics.'
        tiny = 'roman。roman'

        self.assertFalse(romanized_article_metrics(hanlo)['all_romanized'])
        self.assertFalse(romanized_article_metrics(hanlo)['flagged'])
        self.assertFalse(romanized_article_metrics(parallel)['all_romanized'])
        self.assertTrue(romanized_article_metrics(parallel)['flagged'])
        self.assertFalse(romanized_article_metrics(english)['all_romanized'])
        self.assertTrue(romanized_article_metrics(english)['flagged'])
        self.assertFalse(romanized_article_metrics(tiny)['all_romanized'])
        self.assertFalse(romanized_article_metrics(tiny)['flagged'])

    def test_auto_excludes_all_poj_and_all_tl_and_supports_check_articles_and_override(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            corpus = root / 'corpus.jsonl'
            out_dir = root / 'pilot'
            articles = [
                (
                    'toc',
                    '台文通訊BONG報 388 期',
                    388,
                    '目錄頁，包含台語文資訊kap專欄簡介。',
                ),
                (
                    'all-poj',
                    '做伙來唸詩 - A-pah',
                    388,
                    '《A-pah》/陳俐雯\n\n'
                    'Thiaⁿ-kóng múi 1 ê gín-á lóng ū un-loán ê ka-têng kap hó pêng-iú.\n\n'
                    '#台文通訊BONG報 388期，2026年7月出刊。\n歡迎捐款贊助 李江却台語文教基金會',
                ),
                (
                    'all-tl',
                    '做伙來唸詩 - Luān Tshun-hong',
                    388,
                    '大跤pôo江某\n作者：陳明仁\n\n'
                    'Ka-tsài ū lí ê ài, tshin-tshiūnn tsi̍t tsūn tshun-thinn ê hong khin-khin tshue.\n\n'
                    '#做伙來唸詩 專欄，本文使用教育部推薦漢字kap台羅。\n'
                    '#台文通訊BONG報 388期，2026年7月出刊。',
                ),
                (
                    'hanlo',
                    '漢羅文章',
                    388,
                    '甲bái乙，台灣話真媠，逐家做伙講台語，mā愛寫台文。',
                ),
                (
                    'parallel',
                    '對照文章',
                    388,
                    (
                        '阮阿媽講過一擺故事，逐家聽了足歡喜。\n'
                        'Goán a-má kóng--kòe chi̍t pái kò͘-sū, ta̍k-ke thiaⁿ liáu chiok hoaⁿ-hí.\n'
                    ) * 2,
                ),
                (
                    'english',
                    'English Note',
                    388,
                    'This English paragraph discusses Taiwanese literature and editorial notes without diacritics.',
                ),
                (
                    'other-issue',
                    '別期文章',
                    389,
                    '戊bái己，別期內容。',
                ),
            ]
            docs = []
            for identity, title, issue, text in articles:
                row = doc(text)
                row['id'] = identity
                row['metadata']['title'] = title
                row['metadata']['tags'] = [f'issue:{issue}']
                docs.append(row)
            corpus.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in docs))
            original = corpus.read_bytes()

            harvest_script = str(Path(__file__).with_name('harvest.py'))
            check_cmd = [
                sys.executable, harvest_script,
                '--corpus', str(corpus), '--issue', '388', '--check-articles',
            ]
            check_res = subprocess.run(check_cmd, check=True, capture_output=True, text=True)
            self.assertEqual([p.name for p in root.iterdir()], ['corpus.jsonl'])
            report = json.loads(check_res.stdout)
            self.assertEqual(report['excluded_catalog_ids'], ['toc'])
            self.assertEqual([row['id'] for row in report['auto_excluded']], ['all-poj', 'all-tl'])
            self.assertEqual([row['id'] for row in report['flagged']], ['parallel', 'english'])

            harvest_cmd = [
                sys.executable, harvest_script,
                '--corpus', str(corpus), '--issue', '388', '--out', str(out_dir),
            ]
            subprocess.run(harvest_cmd, check=True, capture_output=True, text=True)
            summary = json.loads((out_dir / 'summary.json').read_text())
            groups = json.loads((out_dir / 'groups.json').read_text())
            self.assertTrue(summary['romanized_article_exclusions']['enabled'])
            self.assertEqual(summary['romanized_article_exclusions']['document_ids'], ['all-poj', 'all-tl'])
            self.assertEqual(
                [a['id'] for a in summary['article_inventory']],
                ['hanlo', 'parallel', 'english'],
            )
            expected_chars = sum(len(d['text']) for d in docs if d['id'] in {'hanlo', 'parallel', 'english'})
            self.assertEqual(summary['baseline']['article_count'], 3)
            self.assertEqual(summary['baseline']['source_characters'], expected_chars)
            occ_docs = {occ['document_id'] for group in groups for occ in group['occurrences']}
            self.assertEqual(occ_docs, {'hanlo', 'parallel', 'english'})
            self.assertEqual(corpus.read_bytes(), original)

            # Manually excluding an auto-detected all-POJ article stays valid and moves it to article_exclusions.
            (out_dir / 'excluded-articles.json').write_text('["all-poj"]')
            subprocess.run(harvest_cmd, check=True, capture_output=True, text=True)
            with_manual = json.loads((out_dir / 'summary.json').read_text())
            self.assertEqual(with_manual['article_exclusions']['document_ids'], ['all-poj'])
            self.assertEqual(with_manual['romanized_article_exclusions']['document_ids'], ['all-tl'])

            # --include-romanized-articles restores auto-excluded articles while honoring manual exclusions.
            subprocess.run(
                harvest_cmd + ['--include-romanized-articles'],
                check=True, capture_output=True, text=True,
            )
            included = json.loads((out_dir / 'summary.json').read_text())
            self.assertFalse(included['romanized_article_exclusions']['enabled'])
            self.assertEqual(included['romanized_article_exclusions']['document_ids'], [])
            self.assertEqual(included['article_exclusions']['document_ids'], ['all-poj'])
            self.assertEqual(
                [a['id'] for a in included['article_inventory']],
                ['all-tl', 'hanlo', 'parallel', 'english'],
            )


class ExtractionTests(unittest.TestCase):
    def test_curated_ignore_also_retains_independent_tracked_status(self):
        forms = ['ê', 'mā', 'beh', 'm̄']
        groups = [{'key': form, 'normalized_tl': form} for form in forms]
        groups.append({'key': 'ê鞋', 'normalized_forms': ['ê鞋']})
        preferred = {form: [{'id': i, 'preferred_form': form}]
                     for i, form in enumerate(forms, 1)}
        curated, tracked, unparseable = apply_final_exclusions(groups, set(forms), preferred)
        self.assertEqual(curated, set())
        self.assertEqual(tracked, set(forms))
        self.assertEqual(unparseable, set())
        self.assertTrue(all(g['exclusion_reason'] == 'tracked_preferred_form' for g in groups[:4]))
        self.assertIsNone(groups[-1]['exclusion_reason'])
        curated, tracked, _ = apply_final_exclusions(groups, set(), preferred)
        self.assertEqual(curated, set())
        self.assertEqual(tracked, set(forms))

    def test_handled_custom_requests_require_the_recorded_entry_and_pair(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            entry = root / 'entry.toml'
            entry.write_text('id = 671\npreferred_form = "liô心"\ncanonical_tl = "liô-sim"\n')
            resolution = {'anchor_key': 'liô', 'prompt': 'use "liô心"', 'entry_id': 671,
                          'preferred_form': 'liô心', 'canonical_tl': 'liô-sim'}
            path = root / 'handled.json'
            path.write_text(json.dumps([resolution]))
            records = [{'id': 671, 'path': 'entry.toml'}]
            self.assertEqual(verified_custom_resolutions(path, records, root), [resolution])
            self.assertEqual(verified_custom_resolutions(path, [], root), [])
            entry.write_text('id = 671\npreferred_form = "liô"\ncanonical_tl = "liô"\n')
            self.assertEqual(verified_custom_resolutions(path, records, root), [])

    def test_preserves_marks_hyphens_nasalization_and_numeric_tones(self):
        text = "M̄驚Kho̍k-kho̍k-tsông，chiâⁿ kap goa2 siuN7"
        self.assertEqual([text[a:b] for a, b in spans(text)],
                         ["M̄", "Kho̍k-kho̍k-tsông", "chiâⁿ", "kap", "goa2", "siuN7"])

    def test_leading_neutral_marker_is_part_of_anchor_and_offsets(self):
        text = "好--ah。ah。來--lah。m̄--koh。你甘願--ah--。-ah"
        rows = list(occurrences(doc(text), 6))
        self.assertEqual([r['anchor'] for r in rows],
                         ['--ah', 'ah', '--lah', 'm̄--koh', '--ah', 'ah'])
        for row in rows:
            self.assertEqual(text[row['anchor_start']:row['anchor_end']], row['anchor'])

    def test_common_form_does_not_remove_a_compound(self):
        rows = list(occurrences(doc("伊m̄驚m̄-koh走"), 6))
        self.assertEqual([r["anchor"] for r in rows if r["key"] != key("m̄")], ["m̄-koh"])

    def test_offsets_and_source_are_unchanged(self):
        source = doc("甲乙丙丁戊己庚辛M̄驚露水，穿tsat仔。")
        for row in occurrences(source, 6):
            self.assertEqual(row["anchor"], source["text"][row["anchor_start"]:row["anchor_end"]])
            self.assertEqual(row["snippet"], source["text"][row["context_start"]:row["context_end"]])
            self.assertNotIn("，", row["snippet"])
        self.assertEqual(source["text"], "甲乙丙丁戊己庚辛M̄驚露水，穿tsat仔。")

    def test_combining_mark_is_not_cut_at_context_edge(self):
        rows = list(occurrences(doc("甲M̄ê乙"), 1))
        self.assertEqual(rows[0]["snippet"], "甲M̄ê乙")

    def test_union_avoids_double_counting_overlaps(self):
        self.assertEqual(merged([(0, 5), (3, 7), (9, 10)]), [[0, 7], [9, 10]])
        rows = [{"document_id": "a", "context_start": 0, "context_end": 5},
                {"document_id": "a", "context_start": 3, "context_end": 7}]
        self.assertEqual(coverage(rows, {"a": "0123456789"}, "context"), 7)

    def test_retains_unaccented_anchors_and_pure_romanized_lines(self):
        rows = list(occurrences(doc("拍暗bong。thang kap。穿tsat仔"), 6))
        self.assertEqual([r["anchor"] for r in rows], ["bong", "thang", "kap", "tsat"])

    def test_double_hyphen_has_no_dangling_separator(self):
        text = "khok--一下 m̄--koh"
        self.assertEqual([text[a:b] for a, b in spans(text)], ["khok", "m̄--koh"])

    def test_context_does_not_cut_a_neighboring_romanized_span(self):
        row = list(occurrences(doc("伊kap kho̍k-kho̍k-tsông做伙"), 3))[0]
        self.assertIn("kho̍k-kho̍k-tsông", row["snippet"])

    def test_preferred_index_covers_every_written_form_without_reading_aliases(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'tools').mkdir()
            shutil.copyfile(Path(__file__).resolve().parents[1] / 'lexicon.py', root / 'tools/lexicon.py')
            (root / 'schema').mkdir()
            shutil.copyfile(Path(__file__).resolve().parents[2] / 'schema/entry.schema.json',
                            root / 'schema/entry.schema.json')
            entries = root / "entries" / "zero" / "e"
            entries.mkdir(parents=True)
            (entries / "one.toml").write_text('id = 1\npreferred_form = "ē-tàng"\ncanonical_tl = "ē-tàng"\n')
            (entries / "two.toml").write_text('id = 2\npreferred_form = "ē"\ncanonical_tl = "ē"\n')
            (entries / "three.toml").write_text('id = 3\npreferred_form = "會曉"\ncanonical_tl = "ē-hiáu"\nalternate_readings = ["ē-sái"]\n')
            for entry_path in entries.glob('*.toml'):
                if 'alternate_readings' not in entry_path.read_text():
                    entry_path.write_text(entry_path.read_text() + 'alternate_readings = []\n')
            (entries / 'four.toml').write_text('id = 4\npreferred_form = "想beh"\ncanonical_tl = "siūnn-beh"\nalternate_readings = ["siūnn-bueh"]\n')
            for path in entries.glob('*.toml'):
                with path.open('a') as stream:
                    stream.write('moe_forms = []\nreview_status = "imported"\nschema_version = 1\n'
                                 '\n[[sources]]\nurl = "https://example.com/fixture"\nlocator = "test word"\n')
            records, index = preferred_index(root)
            self.assertEqual(len(records), 4)
            self.assertEqual(set(index), {"ē-tàng", "ē", "會曉", "想beh", "想bueh"})
            self.assertIn(key("Ē-tàng"), index)
            for form in ["ē-hiáu", "ē-sái", "e-tang", "ē--tàng"]:
                self.assertNotIn(key(form), index)
            self.assertEqual(index["ē-tàng"][0]["id"], 1)
            self.assertEqual(index["想bueh"][0]["id"], 4)
            self.assertEqual(index['想bueh'][0]['multi_syllable_written_forms'], ['想beh','想bueh'])
            self.assertEqual(index['ē'][0]['multi_syllable_written_forms'], [])
            for record in records:
                self.assertEqual(record['sha256'], hashlib.sha256((root / record['path']).read_bytes()).hexdigest())
            with mock.patch('tomllib.loads', side_effect=AssertionError('Warm harvest must use the entry cache')):
                self.assertEqual(preferred_index(root), (records, index))
            # Byte provenance changes even when only a TOML comment changes.
            path = entries / 'one.toml'
            path.write_text(path.read_text() + '\n# Fixture comment\n')
            updated, _ = preferred_index(root)
            self.assertNotEqual(next(row['sha256'] for row in updated if row['id'] == 1),
                                next(row['sha256'] for row in records if row['id'] == 1))
            (entries / 'four.toml').unlink()
            _, after_delete = preferred_index(root)
            self.assertNotIn('想bueh', after_delete)

    def test_preferred_index_tracks_accepted_forms_for_every_reading(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'tools').mkdir()
            shutil.copyfile(Path(__file__).resolve().parents[1] / 'lexicon.py', root / 'tools/lexicon.py')
            (root / 'schema').mkdir()
            shutil.copyfile(Path(__file__).resolve().parents[2] / 'schema/entry.schema.json',
                            root / 'schema/entry.schema.json')
            entries = root / 'entries' / 'm' / 'mi'
            entries.mkdir(parents=True)
            (entries / 'one.toml').write_text(
                'id = 1\npreferred_form = "mî-tsinn"\ncanonical_tl = "mî-tsinn"\nalternate_readings = ["mî-tsiânn"]\n'
                'accepted_forms = ["綿tsinn"]\nmoe_forms = []\nreview_status = "imported"\nschema_version = 1\n'
                '\n[[sources]]\nurl = "https://example.com/fixture"\nlocator = "test word"\n')
            records, index = preferred_index(root)
            self.assertEqual(set(index), {'mî-tsinn', 'mî-tsiânn', '綿tsinn', '綿tsiânn'})
            self.assertEqual(records[0]['accepted_forms'], ['綿tsinn'])
            self.assertIn('綿tsinn', records[0]['multi_syllable_written_forms'])

    def test_magazine_context_does_not_exclude_other_bong_occurrences(self):
        text = '《台文通訊BONG報》kap拍暗bong。台文通訊BONG報'
        rows = list(occurrences(doc(text), 6, ['台文通訊BONG報']))
        self.assertEqual([r['anchor'] for r in rows], ['kap', 'bong'])
        for row in rows:
            self.assertNotIn('台文通訊BONG報', row['snippet'])
            self.assertEqual(text[row['anchor_start']:row['anchor_end']], row['anchor'])

    def test_context_exclusion_does_not_remove_a_whole_clause_or_create_fragments(self):
        text = 'hip相台文通訊BONG報kā伊拍暗bong'
        rows = list(occurrences(doc(text), 6, ['台文通訊BONG報']))
        self.assertEqual([r['anchor'] for r in rows], ['hip', 'kā', 'bong'])
        self.assertTrue(all('台文通訊BONG報' not in r['clause'] for r in rows))
        self.assertEqual(list(occurrences(doc('foobar'), 6, ['foo'])), [])


if __name__ == "__main__":
    unittest.main()
