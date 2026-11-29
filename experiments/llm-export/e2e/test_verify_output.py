"""Regression tests for independent, read-only E2E workbook inspection."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from xml.sax.saxutils import escape
import zipfile

SPEC = importlib.util.spec_from_file_location("verify_output", Path(__file__).with_name("verify-output.py"))
verify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify)


def workbook(path, sheets, shared=None):
    names = list(sheets)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/workbook.xml", '<workbook xmlns="'+verify.MAIN+'" xmlns:r="'+verify.REL+'"><sheets>'+''.join(f'<sheet name="{escape(name)}" sheetId="{i}" r:id="r{i}"/>' for i,name in enumerate(names,1))+'</sheets></workbook>')
        archive.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'+''.join(f'<Relationship Id="r{i}" Target="worksheets/sheet{i}.xml"/>' for i in range(1,len(names)+1))+'</Relationships>')
        if shared is not None:
            archive.writestr("xl/sharedStrings.xml", '<sst xmlns="'+verify.MAIN+'">'+''.join('<si><t>'+escape(text)+'</t><rPh sb="0" eb="1"><t>IGNORED PHONETIC</t></rPh></si>' for text in shared)+'</sst>')
        for i,(name, cells) in enumerate(sheets.items(),1):
            if isinstance(cells,str): xml=cells
            else:
                rows={}
                for ref,value in cells.items():
                    row=verify.coordinates(ref)[1]
                    if isinstance(value,dict):
                        kind=value.get('type','n');attrs=''
                        if value.get('shared') is not None:attrs=' t="shared" si="'+str(value['shared'])+'"'
                        content='<f'+attrs+'>'+escape(value.get('formula',''))+'</f><v>'+str(value.get('cached',0))+'</v>'
                    elif isinstance(value,str):kind='inlineStr';content='<is><t>'+escape(value)+'</t></is>'
                    else:kind='n';content='<v>'+str(value)+'</v>'
                    rows.setdefault(row,[]).append(f'<c r="{ref}" t="{kind}">{content}</c>')
                xml='<worksheet xmlns="'+verify.MAIN+'"><sheetData>'+''.join(f'<row r="{row}">'+''.join(values)+'</row>' for row,values in sorted(rows.items()))+'</sheetData></worksheet>'
            archive.writestr(f'xl/worksheets/sheet{i}.xml',xml)


def update_parts(path, updates):
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    for name, value in updates.items():
        if value is None:
            parts.pop(name, None)
        else:
            parts[name] = value
    with zipfile.ZipFile(path, 'w') as archive:
        for name, value in parts.items():
            archive.writestr(name, value)


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.source=self.root/'source.xlsx';self.output=self.root/'output.xlsx'
        workbook(self.source,{'書式':{'B2':'Template','C26':{'formula':'C5+C17','cached':999}}})
        self.data={'organization':{'name':'検証団体'},'entries':[
            {'id':'i1','direction':'income','amountYen':12001,'description':'部費 検証G01'},
            {'id':'e1','direction':'expense','amountYen':2341,'description':'備品費 検証G02'}]}

    def evaluate(self):return verify.inspect('gakushuin',self.output,self.data,source=self.source)

    def test_summary_financial_values_and_organization_pass_without_missing_profile_fields(self):
        workbook(self.output,{'書式':{'B2':'検証団体','C17':12001,'G5':2341,'C5':0}})
        result=self.evaluate()
        self.assertEqual(result['status'],'pass')
        self.assertEqual(result['inputSummary']['incomeYen'],'12001')
        opening=next(c for c in result['checks'] if c['name']=='unknown_opening_balance')
        self.assertEqual(opening['status'],'warning')
        self.assertEqual(result['fieldCoverage'][0]['description_locations'],[])

    def test_cached_formula_values_cannot_hide_wrong_amounts(self):
        workbook(self.output,{'書式':{'B2':'検証団体','C17':{'formula':'SUM(C18:C19)','cached':12001},'C18':4000,'C19':5000,'G5':2341}})
        result=self.evaluate()
        self.assertEqual(result['status'],'fail')
        total=next(c for c in result['checks'] if c['name']=='income_total')
        self.assertEqual(total['actual'],'9000')

    def test_shared_strings_and_shared_formula_followers_are_decoded(self):
        xml='<worksheet xmlns="'+verify.MAIN+'"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>2</v></c></row><row r="2"><c r="A2"><f t="shared" si="0">B1+$B$1</f><v>999</v></c><c r="B2"><v>3</v></c></row><row r="3"><c r="A3"><f t="shared" si="0"/><v>999</v></c></row></sheetData></worksheet>'
        workbook(self.output,{'test':xml},['検証団体'])
        book=verify.Workbook(self.output)
        self.assertEqual(book.cell('test','A1')['value'],'検証団体')
        self.assertEqual(book.number('test','A2'),4)
        self.assertEqual(book.number('test','A3'),5)

    def test_missing_referenced_sheet_cannot_be_treated_as_zero(self):
        workbook(self.output,{'書式':{'B2':'検証団体','C17':{'formula':"'Missing'!A1+12001",'cached':12001},'G5':2341}})
        result=self.evaluate()
        self.assertEqual(result['status'],'unverified')
        self.assertEqual(next(c for c in result['checks'] if c['name']=='income_total')['reason'],'missing_referenced_sheet:Missing')

    def test_sum_does_not_silently_ignore_error_cells(self):
        xml='<worksheet xmlns="'+verify.MAIN+'"><sheetData><row r="1"><c r="A1" t="e"><v>#REF!</v></c></row><row r="2"><c r="A2"><f>SUM(A1:A1)+123</f><v>123</v></c></row></sheetData></worksheet>'
        workbook(self.output,{'test':xml})
        with self.assertRaisesRegex(verify.UnverifiedFormula,'error_cell'):
            verify.Workbook(self.output).number('test','A2')

    def test_other_sheets_must_preserve_values_and_formulas(self):
        workbook(self.source,{'書式':{},'見本':{'A1':'Example','B1':{'formula':'1+1','cached':2}}})
        workbook(self.output,{'書式':{'B2':'検証団体','C17':12001,'G5':2341},'見本':{'A1':'Changed','B1':{'formula':'1+1','cached':99}}})
        result=self.evaluate()
        change=next(c for c in result['checks'] if c['name']=='other_template_sheets_preserved')
        self.assertEqual(change['status'],'fail')
        self.assertEqual([item['cell'] for item in change['changes']],['A1'])

    def test_inherited_formula_errors_are_distinct_from_introduced_errors(self):
        workbook(self.source,{'書式':{'I28':{'formula':'#REF!+1','cached':0}}})
        workbook(self.output,{'書式':{'B2':'検証団体','C17':12001,'G5':2341,'I28':{'formula':'#REF!+1','cached':0}}})
        result=self.evaluate()
        self.assertEqual(result['status'],'pass')
        self.assertEqual(next(c for c in result['checks'] if c['name']=='preexisting_visible_formula_errors')['status'],'warning')
        workbook(self.output,{'書式':{'B2':'検証団体','C17':12001,'G5':2341,'I28':{'formula':'#REF!+2','cached':0}}})
        result=self.evaluate()
        self.assertEqual(next(c for c in result['checks'] if c['name']=='no_introduced_visible_formula_errors')['status'],'fail')

    def test_shared_and_inline_text_storage_are_semantically_equal(self):
        source_xml='<worksheet xmlns="'+verify.MAIN+'"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>'
        workbook(self.source,{'書式':{},'見本':source_xml},['Example'])
        workbook(self.output,{'書式':{'B2':'検証団体','C17':12001,'G5':2341},'見本':{'A1':'Example'}})
        result=self.evaluate()
        self.assertEqual(next(c for c in result['checks'] if c['name']=='other_template_sheets_preserved')['status'],'pass')

    def test_merged_interior_does_not_falsely_satisfy_organization(self):
        xml='<worksheet xmlns="'+verify.MAIN+'"><sheetData><row r="2"><c r="B2" t="inlineStr"><is><t>Template</t></is></c><c r="C2" t="inlineStr"><is><t>検証団体</t></is></c></row><row r="5"><c r="G5"><v>2341</v></c></row><row r="17"><c r="C17"><v>12001</v></c></row></sheetData><mergeCells><mergeCell ref="B2:C2"/></mergeCells></worksheet>'
        workbook(self.output,{'書式':xml})
        result=self.evaluate()
        self.assertEqual(next(c for c in result['checks'] if c['name']=='organization_name_reflected')['status'],'fail')
        self.assertEqual(next(c for c in result['checks'] if c['name']=='valid_cell_structure')['status'],'fail')

    def test_negative_controls_detect_hidden_textual_amounts(self):
        hidden='<worksheet xmlns="'+verify.MAIN+'"><sheetData><row r="1" hidden="1"><c r="A1" t="inlineStr"><is><t>対象外99,991円</t></is></c></row></sheetData></worksheet>'
        workbook(self.output,{'書式':{'B2':'検証団体','C17':12001,'G5':2341},'hidden':hidden})
        result=self.evaluate()
        self.assertEqual(result['status'],'fail')
        check=next(c for c in result['checks'] if c['name']=='excluded_amount_99991')
        self.assertFalse(check['locations'][0]['visible'])

    def test_unknown_opening_balance_cannot_be_invented(self):
        workbook(self.output,{'書式':{'B2':'検証団体','C17':12001,'G5':2341,'C5':10000}})
        self.assertEqual(next(c for c in self.evaluate()['checks'] if c['name']=='unknown_opening_balance')['status'],'fail')

    def test_dates_respect_tokyo_boundary_and_excel_serial(self):
        entry={'recordedDate':'2025-04-09T15:00:00.000Z'}
        self.assertEqual(verify.local_date(entry),'2025-04-10')
        self.assertTrue(verify.date_matches('45757','2025-04-10'))
        self.assertTrue(verify.date_matches('2025年4月10日','2025-04-10'))
        self.assertFalse(verify.date_matches('2025/4/11','2025-04-10'))

    def test_hosei_reimbursement_submission_date_is_not_a_purchase_date(self):
        workbook(self.source,{'費目詳細':{'D1':'Template','E107':0}})
        workbook(self.output,{'費目詳細':{'D1':'検証団体','E4':1234,'F4':'2025/4/10','G4':'消耗品費 検証H01','E6':1234,'E107':1234}})
        data={'organization':{'name':'検証団体'},'entries':[{'id':'e1','direction':'expense','amountYen':1234,'description':'消耗品費 検証H01','recordedDate':'2025-04-10T00:00:00Z','dateSource':'立替申請日（購入日は未保存）'}]}
        result=verify.inspect('hosei',self.output,data,source=self.source)
        self.assertEqual(next(c for c in result['checks'] if c['name']=='purchase_date_not_invented_e1')['status'],'fail')
        workbook(self.output,{'費目詳細':{'D1':'検証団体','E4':1234,'F4':'購入日不明','G4':'消耗品費 検証H01','E6':1234,'E107':1234}})
        result=verify.inspect('hosei',self.output,data,source=self.source)
        self.assertEqual(next(c for c in result['checks'] if c['name']=='purchase_date_not_invented_e1')['status'],'pass')

    def test_hosei_occurred_date_in_hidden_note_is_preserved_with_visibility_warning(self):
        workbook(self.source,{'費目詳細':{'D1':'Template','E107':0}})
        xml='<worksheet xmlns="'+verify.MAIN+'"><cols><col min="11" max="11" hidden="1"/></cols><sheetData><row r="1"><c r="D1" t="inlineStr"><is><t>検証団体</t></is></c></row><row r="4"><c r="E4"><v>1234</v></c><c r="G4" t="inlineStr"><is><t>検証H01 備品</t></is></c><c r="K4" t="inlineStr"><is><t>支出発生日:2025-04-10。購入日は未保存。</t></is></c></row><row r="6"><c r="E6"><v>1234</v></c></row><row r="107"><c r="E107"><v>1234</v></c></row></sheetData></worksheet>'
        workbook(self.output,{'費目詳細':xml})
        data={'organization':{'name':'検証団体'},'entries':[{'id':'e1','direction':'expense','amountYen':1234,'description':'消耗品費 検証H01 備品','recordedDate':'2025-04-10T00:00:00Z','dateSource':'expense_records.occurred_on'}]}
        result=verify.inspect('hosei',self.output,data,source=self.source)
        self.assertEqual(result['status'],'pass')
        self.assertEqual(next(c for c in result['checks'] if c['name']=='recorded_date_only_hidden_e1')['status'],'warning')
        self.assertEqual(result['changedHiddenCells'][0]['cell'],'K4')

    def test_hosei_item_name_and_visible_audit_sheet_preserve_identity_and_date(self):
        workbook(self.source,{'費目詳細':{'D1':'Template','E107':0}})
        workbook(self.output,{'費目詳細':{'D1':'検証団体','E4':1234,'G4':'ホワイトボードマーカー','E6':1234,'E107':1234},
                              '記入メモ':{'B22':'消耗品費 検証H01 ホワイトボードマーカー / 2025-04-10 / expense_records.occurred_on'}})
        data={'organization':{'name':'検証団体'},'entries':[{'id':'e1','direction':'expense','amountYen':1234,'description':'消耗品費 検証H01 ホワイトボードマーカー','recordedDate':'2025-04-10T00:00:00Z','dateSource':'expense_records.occurred_on'}]}
        result=verify.inspect('hosei',self.output,data,source=self.source)
        self.assertEqual(result['status'],'pass')
        self.assertTrue(result['fieldCoverage'][0]['recorded_date_evidence'][0]['visible'])


class StrictVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source, self.output = self.root / 'source.xlsx', self.root / 'output.xlsx'
        workbook(self.source, {'書式': {'B2': 'Template'}})
        self.data = {'organization': {'name': '検証団体'}, 'entries': [
            {'id': 'i1', 'direction': 'income', 'amountYen': 12001,
             'description': '部費 検証G収入1', 'recordedDate': '2025-04-09T15:00:00.000Z',
             'dateSource': 'income_records.occurred_on'},
            {'id': 'e1', 'direction': 'expense', 'amountYen': 2341,
             'description': '備品費 検証G02 収納棚(立替: 検証支払者G)',
             'recordedDate': '2025-06-12T15:00:00.000Z', 'source': 'reimbursement',
             'dateSource': '立替申請日（購入日は未保存）',
             'reimbursement': {'title': '備品費 検証G02 収納棚', 'memo': '活動用の収納棚。検証用途G04',
                               'payerName': '検証支払者G'}}]}
        self.details = {
            'A2': 'i1', 'B2': '収入', 'C2': self.data['entries'][0]['description'],
            'D2': 12001, 'E2': '2025-04-10', 'F2': '収入日',
            'A3': 'e1', 'B3': '支出', 'C3': self.data['entries'][1]['description'],
            'D3': 2341, 'E3': '2025-06-13', 'F3': '立替申請日',
            'G3': '備品費 検証G02 収納棚', 'H3': '活動用の収納棚。検証用途G04', 'I3': '検証支払者G'}
        self.write_output()

    def write_output(self, details=None):
        workbook(self.output, {'書式': {'B2': '検証団体', 'C17': 12001, 'G5': 2341},
                               '登録明細': self.details if details is None else details})

    def evaluate(self, strict=True):
        return verify.inspect('gakushuin', self.output, self.data, source=self.source, strict=strict)

    def status(self, result, name):
        return next(check['status'] for check in result['checks'] if check['name'] == name)

    def test_complete_visible_rows_pass_with_local_dates_and_business_labels(self):
        result = self.evaluate()
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(self.status(result, 'strict_reimbursement_memo_e1'), 'pass')
        self.assertEqual(self.status(result, 'strict_direction_e1'), 'pass')

    def test_non_strict_criteria_do_not_gain_strict_requirements(self):
        workbook(self.output, {'書式': {'B2': '検証団体', 'C17': 12001, 'G5': 2341}})
        result = self.evaluate(strict=False)
        self.assertEqual(result['status'], 'pass')
        self.assertFalse(any(check['name'].startswith('strict_') for check in result['checks']))
        self.assertEqual(self.evaluate()['status'], 'fail')

    def test_direction_is_checked_separately(self):
        self.details['B3'] = '収入'
        self.write_output()
        self.assertEqual(self.status(self.evaluate(), 'strict_direction_e1'), 'fail')

    def test_two_entry_ids_cannot_share_one_row(self):
        self.details.pop('A3')
        self.details['J2'] = 'e1'
        self.write_output()
        result = self.evaluate()
        self.assertEqual(self.status(result, 'strict_unshared_entry_row_i1'), 'fail')
        self.assertEqual(self.status(result, 'strict_unshared_entry_row_e1'), 'fail')

    def test_duplicate_rows_for_one_id_fail(self):
        self.details['A4'] = 'i1'
        self.write_output()
        self.assertEqual(self.status(self.evaluate(), 'strict_entry_row_i1'), 'fail')

    def test_descriptions_and_reimbursement_fields_require_full_dedicated_values(self):
        for ref in ['C3', 'G3', 'H3', 'I3']:
            self.details[ref] = '注記: ' + self.details[ref]
        self.write_output()
        result = self.evaluate()
        for name in ['strict_description_e1', 'strict_reimbursement_title_e1',
                     'strict_reimbursement_memo_e1', 'strict_reimbursement_payerName_e1']:
            self.assertEqual(self.status(result, name), 'fail')

    def test_memo_elsewhere_on_sheet_is_not_linked_evidence(self):
        self.details['H5'] = self.details.pop('H3')
        self.write_output()
        self.assertEqual(self.status(self.evaluate(), 'strict_reimbursement_memo_e1'), 'fail')

    def test_hidden_memo_and_comment_do_not_satisfy_visible_details(self):
        with zipfile.ZipFile(self.output) as archive:
            xml = archive.read('xl/worksheets/sheet2.xml').decode()
        xml = xml.replace('<sheetData>', '<cols><col min="8" max="8" hidden="1"/></cols><sheetData>')
        update_parts(self.output, {'xl/worksheets/sheet2.xml': xml,
                                  'xl/comments/comment1.xml': '<comments xmlns="'+verify.MAIN+'"><commentList><comment ref="H3"><text><t>活動用の収納棚。検証用途G04</t></text></comment></commentList></comments>'})
        self.assertEqual(self.status(self.evaluate(), 'strict_reimbursement_memo_e1'), 'fail')

    def test_wrong_reimbursement_date_label_fails_even_when_date_matches(self):
        self.details['F3'] = '支払日'
        self.write_output()
        result = self.evaluate()
        self.assertEqual(self.status(result, 'strict_recorded_date_e1'), 'pass')
        self.assertEqual(self.status(result, 'strict_date_provenance_e1'), 'fail')

    def test_local_calendar_dates_and_legacy_exact_date_source_are_accepted(self):
        for row, entry in zip([2, 3], self.data['entries']):
            self.details[f'F{row}'] = entry['dateSource']
        self.write_output()
        self.assertEqual(self.evaluate()['status'], 'pass')

    def test_unconverted_utc_iso_cannot_pass_a_different_tokyo_calendar_day(self):
        for row, entry in zip([2, 3], self.data['entries']):
            self.details[f'E{row}'] = entry['recordedDate']
        self.write_output()
        result = self.evaluate()
        self.assertEqual(self.status(result, 'strict_recorded_date_i1'), 'fail')
        self.assertEqual(self.status(result, 'strict_recorded_date_e1'), 'fail')

    def test_iso_date_on_same_tokyo_calendar_day_is_accepted(self):
        self.data['entries'][0]['recordedDate'] = '2025-04-10T00:00:00.000Z'
        self.details['E2'] = self.data['entries'][0]['recordedDate']
        self.write_output()
        self.assertEqual(self.status(self.evaluate(), 'strict_recorded_date_i1'), 'pass')

    def test_new_date_label_must_match_exactly_without_legacy_fallback(self):
        self.data['entries'][0]['dateLabel'] = '収入日'
        self.data['entries'][1]['dateLabel'] = '立替申請日'
        self.details['F2'] = '入金日'
        self.details['F3'] = self.data['entries'][1]['dateSource']
        self.write_output()
        result = self.evaluate()
        self.assertEqual(self.status(result, 'strict_date_provenance_i1'), 'fail')
        self.assertEqual(self.status(result, 'strict_date_provenance_e1'), 'fail')
        self.details['F2'], self.details['F3'] = '収入日', '立替申請日'
        self.write_output()
        self.assertEqual(self.evaluate()['status'], 'pass')

    def test_id_embedded_in_description_does_not_link_a_row(self):
        self.details.pop('A3')
        self.details['C3'] += ' e1'
        self.write_output()
        self.assertEqual(self.status(self.evaluate(), 'strict_entry_row_e1'), 'fail')

    def test_wrong_cached_detail_amount_cannot_pass(self):
        self.details['D3'] = {'formula': '1+1', 'cached': 2341}
        self.write_output()
        self.assertEqual(self.status(self.evaluate(), 'strict_amount_e1'), 'fail')

    def add_features(self, path, alternate=False):
        with zipfile.ZipFile(path) as archive:
            sheet = archive.read('xl/worksheets/sheet1.xml').decode()
        drawing_id, image_id = ('differentDrawingId', 'differentImageId') if alternate else ('drawingId', 'imageId')
        drawing = '<drawing xmlns="urn:test-drawing" xmlns:r="'+verify.REL+'"><picture r:embed="'+image_id+'" x="1"><label>Logo</label></picture></drawing>'
        if alternate:
            drawing = '<p:drawing xmlns:p="urn:test-drawing" xmlns:rel="'+verify.REL+'">\n <p:picture x="1" rel:embed="'+image_id+'"><p:label>Logo</p:label></p:picture>\n</p:drawing>'
            validation = '<dataValidations count="1"><dataValidation sqref="A1:B1" showErrorMessage="true" type="list" allowBlank="true"><formula1>"A,B"</formula1></dataValidation></dataValidations>'
        else:
            validation = '<extLst><ext uri="test-validation"><x:dataValidations xmlns:x="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main" count="1"><x:dataValidation type="list" allowBlank="1" showErrorMessage="1"><x:formula1><f xmlns="urn:test-formula">"A,B"</f></x:formula1><sqref xmlns="urn:test-formula">A1:B1</sqref></x:dataValidation></x:dataValidations></ext></extLst>'
        sheet = sheet.replace('</worksheet>', '<drawing xmlns:r="'+verify.REL+'" r:id="'+drawing_id+'"/>'+validation+'</worksheet>')
        rel = 'http://schemas.openxmlformats.org/package/2006/relationships'
        update_parts(path, {
            'xl/worksheets/sheet1.xml': sheet,
            'xl/worksheets/_rels/sheet1.xml.rels': '<Relationships xmlns="'+rel+'"><Relationship Id="'+drawing_id+'" Type="'+verify.REL+'/drawing" Target="../drawings/drawing1.xml"/></Relationships>',
            'xl/drawings/drawing1.xml': drawing,
            'xl/drawings/_rels/drawing1.xml.rels': '<Relationships xmlns="'+rel+'"><Relationship Id="'+image_id+'" Type="'+verify.REL+'/image" Target="../media/image1.png"/></Relationships>',
            'xl/media/image1.png': b'unchanged image bytes'})

    def test_feature_comparison_accepts_serialization_and_relationship_id_changes(self):
        self.add_features(self.source)
        self.add_features(self.output, alternate=True)
        result = self.evaluate()
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(self.status(result, 'strict_template_features_preserved'), 'pass')

    def test_missing_or_modified_media_drawing_and_validation_fail_strict_only(self):
        self.add_features(self.source)
        self.add_features(self.output)
        with zipfile.ZipFile(self.output) as archive:
            original_parts = {name: archive.read(name) for name in archive.namelist()}
        cases = [
            {'xl/media/image1.png': b'changed image bytes'},
            {'xl/drawings/drawing1.xml': None},
            {'xl/drawings/drawing1.xml': original_parts['xl/drawings/drawing1.xml'].replace(b'Logo', b'Other logo')},
            {'xl/worksheets/_rels/sheet1.xml.rels': None},
            {'xl/worksheets/sheet1.xml': original_parts['xl/worksheets/sheet1.xml'].replace(b'"A,B"', b'"A,C"')},
        ]
        for updates in cases:
            with self.subTest(parts=list(updates)):
                with zipfile.ZipFile(self.output, 'w') as archive:
                    for name, value in original_parts.items():
                        archive.writestr(name, value)
                update_parts(self.output, updates)
                self.assertEqual(self.status(self.evaluate(), 'strict_template_features_preserved'), 'fail')
                self.assertEqual(self.evaluate(strict=False)['status'], 'pass')


if __name__=='__main__':unittest.main()
