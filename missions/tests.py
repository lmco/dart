# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#

import csv
import io
import json
import os
import tempfile

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from .extras.findings_export import (
    build_findings_export,
    render_findings_export,
)
from .models import (
    BusinessArea,
    ClassificationLegend,
    Color,
    DARTDynamicSettings,
    Host,
    Mission,
    SupportingData,
    TestDetail,
)


class FindingsExportTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.user = get_user_model().objects.create_user(
            username='tester',
            email='tester@example.com',
            password='password123',
        )
        self.business_area = BusinessArea.objects.create(name='Cyber Operations')

        text_color = Color.objects.create(display_text='WhiteText', hex_color_code='ffffff')
        bg_color = Color.objects.create(display_text='GreenBg', hex_color_code='006600')
        self.classification = ClassificationLegend.objects.create(
            verbose_legend='UNCLASSIFIED // FOR OFFICIAL USE ONLY',
            short_legend='U//FOUO',
            text_color=text_color,
            background_color=bg_color,
            report_label_color_selection='B',
        )
        dynamic_settings = DARTDynamicSettings.objects.get_as_object()
        dynamic_settings.system_classification = self.classification
        dynamic_settings.host_output_format = '{name} ({ip})'
        dynamic_settings.save()

        self.mission = Mission.objects.create(
            mission_name='Example Assessment / Q4',
            mission_number='M-01',
            business_area=self.business_area,
        )

        self.host_a = Host.objects.create(
            mission=self.mission,
            host_name='web01',
            ip_address='10.10.5.14',
        )
        self.host_b = Host.objects.create(
            mission=self.mission,
            host_name='db01',
            ip_address='10.10.5.20',
        )

        # Reportable test with findings
        self.finding_test = TestDetail.objects.create(
            mission=self.mission,
            test_number=3,
            test_objective='Exposed SSH Service',
            attack_phase='RECON',
            test_description='Scan of the DMZ for externally reachable services.\r\nVerify port exposure.',
            test_result_observation='nmap scan confirmed port 22 open.\nBanner: OpenSSH 8.9',
            findings='SSH service accessible from external network.',
            mitigation='Restrict SSH access to internal networks only.',
            test_case_include_flag=True,
        )
        self.finding_test.target_hosts.add(self.host_a, self.host_b)

        # Reportable test without findings
        self.clean_test = TestDetail.objects.create(
            mission=self.mission,
            test_number=1,
            test_objective='TLS Cipher Check',
            attack_phase='RECON',
            test_description='Validate TLS configuration.',
            test_result_observation='Only TLS 1.3 enabled.',
            findings='',
            mitigation='',
            test_case_include_flag=True,
        )
        self.clean_test.target_hosts.add(self.host_a)

        # Hidden test with findings (must always be skipped)
        self.hidden_test = TestDetail.objects.create(
            mission=self.mission,
            test_number=2,
            test_objective='Hidden Internal Finding',
            attack_phase='EXP',
            findings='Should not appear in exports.',
            mitigation='Internal note.',
            test_case_include_flag=False,
        )

        # Custom sort order puts clean_test first, then finding_test
        self.mission.testdetail_sort_order = json.dumps(
            [self.clean_test.id, self.hidden_test.id, self.finding_test.id]
        )
        self.mission.save(update_fields=['testdetail_sort_order'])


class BuildFindingsExportTests(FindingsExportTestBase):
    def test_findings_only_filters_non_findings_and_hidden_tests(self):
        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            included_file = SupportingData.objects.create(
                test_detail=self.finding_test,
                caption='nmap output',
                include_flag=True,
                test_file=SimpleUploadedFile('nmap_dmz.txt', b'SECRET_FILE_BYTES_NOT_EXPORTED'),
            )
            SupportingData.objects.create(
                test_detail=self.finding_test,
                caption='hidden attachment',
                include_flag=False,
                test_file=SimpleUploadedFile('hidden.txt', b'HIDDEN_BYTES'),
            )

            data = build_findings_export(self.mission.id, findings_only=True)

        self.assertEqual(data['classification'], 'UNCLASSIFIED // FOR OFFICIAL USE ONLY')
        self.assertEqual(data['classification_short'], 'U//FOUO')
        self.assertEqual(data['mission'], 'Example Assessment / Q4')
        self.assertEqual(len(data['findings']), 1)

        item = data['findings'][0]
        self.assertNotIn('severity', item)
        self.assertEqual(item['test_number'], 3)
        self.assertEqual(item['title'], 'Exposed SSH Service')
        self.assertTrue(item['has_findings'])
        self.assertEqual(item['assets'], ['web01 (10.10.5.14)', 'db01 (10.10.5.20)'])
        self.assertEqual(
            item['description'],
            'Scan of the DMZ for externally reachable services.\nVerify port exposure.',
        )
        self.assertEqual(item['finding'], 'SSH service accessible from external network.')
        self.assertEqual(
            item['evidence'],
            'nmap scan confirmed port 22 open.\nBanner: OpenSSH 8.9',
        )
        self.assertEqual(item['remediation'], 'Restrict SSH access to internal networks only.')
        self.assertEqual(
            item['supporting_data'],
            [{'caption': 'nmap output', 'file': included_file.filename()}],
        )

    def test_all_tests_option_includes_reportable_non_finding_in_sort_order(self):
        data = build_findings_export(self.mission.id, findings_only=False)
        titles = [item['title'] for item in data['findings']]
        self.assertEqual(titles, ['TLS Cipher Check', 'Exposed SSH Service'])
        self.assertFalse(data['findings'][0]['has_findings'])
        self.assertTrue(data['findings'][1]['has_findings'])

    def test_two_level_include_flags_match_report_rules(self):
        # Mission-level disable blocks field even when test-level flag is True
        self.mission.findings_include_flag = False
        self.mission.supporting_data_include_flag = False
        self.mission.save()

        # Test-level disable blocks fields even when mission-level flags are True
        self.finding_test.targets_include_flag = False
        self.finding_test.test_description_include_flag = False
        self.finding_test.test_result_observation_include_flag = False
        self.finding_test.mitigation_include_flag = False
        self.finding_test.save()

        data = build_findings_export(self.mission.id, findings_only=True)
        self.assertEqual(len(data['findings']), 1)
        item = data['findings'][0]

        self.assertEqual(item['title'], 'Exposed SSH Service')
        self.assertNotIn('assets', item)
        self.assertNotIn('description', item)
        self.assertNotIn('finding', item)
        self.assertNotIn('evidence', item)
        self.assertNotIn('remediation', item)
        self.assertNotIn('supporting_data', item)


class ExportFormatRenderingTests(FindingsExportTestBase):
    def test_markdown_has_top_bottom_banners_and_portion_markings(self):
        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            SupportingData.objects.create(
                test_detail=self.finding_test,
                caption='scan capture',
                include_flag=True,
                test_file=SimpleUploadedFile('nmap_dmz.txt', b'raw payload contents'),
            )
            data = build_findings_export(self.mission.id, findings_only=True)

        md = render_findings_export(data, 'markdown', findings_only=True)
        lines = md.strip().splitlines()

        self.assertEqual(lines[0], '**UNCLASSIFIED // FOR OFFICIAL USE ONLY**')
        self.assertEqual(lines[-1], '**UNCLASSIFIED // FOR OFFICIAL USE ONLY**')
        self.assertIn('# (U//FOUO) Example Assessment / Q4', md)
        self.assertIn('## (U//FOUO) Test #3: Exposed SSH Service', md)
        self.assertIn('(U//FOUO) Scan of the DMZ for externally reachable services.', md)
        self.assertIn('(U//FOUO) Verify port exposure.', md)
        self.assertIn('(U//FOUO) SSH service accessible from external network.', md)
        self.assertIn('(U//FOUO) nmap scan confirmed port 22 open.', md)
        self.assertIn('(U//FOUO) Restrict SSH access to internal networks only.', md)
        self.assertIn('- (U//FOUO) `nmap_dmz.txt`: scan capture', md)
        self.assertNotIn('raw payload contents', md)
        self.assertNotIn('severity', md.lower())

    def test_csv_includes_classification_columns_and_omits_severity(self):
        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            SupportingData.objects.create(
                test_detail=self.finding_test,
                caption='scan capture',
                include_flag=True,
                test_file=SimpleUploadedFile('nmap_dmz.txt', b'raw payload contents'),
            )
            data = build_findings_export(self.mission.id, findings_only=True)

        csv_text = render_findings_export(data, 'csv', findings_only=True)
        rows = list(csv.DictReader(io.StringIO(csv_text)))

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertNotIn('severity', row)
        self.assertEqual(row['classification'], 'UNCLASSIFIED // FOR OFFICIAL USE ONLY')
        self.assertEqual(row['classification_short'], 'U//FOUO')
        self.assertEqual(row['mission'], 'Example Assessment / Q4')
        self.assertEqual(row['test_number'], '3')
        self.assertEqual(row['title'], 'Exposed SSH Service')
        self.assertEqual(row['assets'], 'web01 (10.10.5.14); db01 (10.10.5.20)')
        self.assertEqual(row['finding'], 'SSH service accessible from external network.')
        self.assertEqual(row['remediation'], 'Restrict SSH access to internal networks only.')
        self.assertIn('nmap_dmz.txt (scan capture)', row['supporting_data'])
        self.assertNotIn('raw payload contents', csv_text)

    def test_empty_short_legend_falls_back_to_verbose_legend_for_markings(self):
        unrestricted = ClassificationLegend.objects.get(verbose_legend='UNRESTRICTED')
        settings_obj = DARTDynamicSettings.objects.get_as_object()
        settings_obj.system_classification = unrestricted
        settings_obj.save()

        data = build_findings_export(self.mission.id, findings_only=True)
        md = render_findings_export(data, 'markdown', findings_only=True)
        csv_text = render_findings_export(data, 'csv', findings_only=True)

        self.assertIn('(UNRESTRICTED) Test #3: Exposed SSH Service', md)
        self.assertNotIn('() ', md)
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        self.assertEqual(rows[0]['classification'], 'UNRESTRICTED')
        self.assertEqual(rows[0]['classification_short'], 'UNRESTRICTED')

    def test_empty_findings_renders_valid_json_markdown_and_csv(self):
        empty_mission = Mission.objects.create(
            mission_name='Clean Assessment',
            mission_number='M-02',
            business_area=self.business_area,
        )
        TestDetail.objects.create(
            mission=empty_mission,
            test_objective='No Issues Found',
            attack_phase='RECON',
            findings='',
            test_case_include_flag=True,
        )

        data = build_findings_export(empty_mission.id, findings_only=True)
        self.assertEqual(data['findings'], [])

        parsed_json = json.loads(render_findings_export(data, 'json', findings_only=True))
        self.assertEqual(parsed_json['classification'], 'UNCLASSIFIED // FOR OFFICIAL USE ONLY')
        self.assertEqual(parsed_json['findings'], [])

        md = render_findings_export(data, 'markdown', findings_only=True)
        lines = md.strip().splitlines()
        self.assertEqual(lines[0], '**UNCLASSIFIED // FOR OFFICIAL USE ONLY**')
        self.assertEqual(lines[-1], '**UNCLASSIFIED // FOR OFFICIAL USE ONLY**')
        self.assertIn('(U//FOUO) No reportable findings found.', md)

        csv_text = render_findings_export(data, 'csv', findings_only=True)
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        self.assertEqual(rows, [])

    def test_zero_test_number_falls_back_to_reportable_index(self):
        mission = Mission.objects.create(
            mission_name='UI Created Tests',
            mission_number='M-03',
            business_area=self.business_area,
        )
        TestDetail.objects.create(
            mission=mission,
            test_objective='First Reportable No Finding',
            attack_phase='RECON',
            findings='',
            test_case_include_flag=True,
        )
        TestDetail.objects.create(
            mission=mission,
            test_objective='Second Reportable Finding',
            attack_phase='EXP',
            findings='Found issue.',
            test_case_include_flag=True,
        )
        data = build_findings_export(mission.id, findings_only=True)
        self.assertEqual(len(data['findings']), 1)
        self.assertEqual(data['findings'][0]['test_number'], 2)

    def test_reeval_reference_test_case_identifier_and_enclave_follow_report_rules(self):
        self.mission.test_case_identifier = 'EXT'
        self.mission.save(update_fields=['test_case_identifier'])

        self.finding_test.enclave = 'DMZ'
        self.finding_test.re_eval_test_case_number = '1'
        self.finding_test.save()

        data = build_findings_export(self.mission.id, findings_only=True)
        self.assertEqual(data['test_case_identifier'], 'EXT')
        item = data['findings'][0]
        self.assertEqual(item['title'], 'Exposed SSH Service')
        self.assertEqual(item['enclave'], 'DMZ')
        self.assertTrue(
            item['description'].startswith(
                'This is a reevaluation; reference previous test case #1\n\n'
            )
        )

        md = render_findings_export(data, 'markdown', findings_only=True)
        self.assertIn('## (U//FOUO) Test #EXT-3: Exposed SSH Service', md)
        self.assertIn('- **Enclave:** (U//FOUO) DMZ', md)
        self.assertIn(
            '(U//FOUO) This is a reevaluation; reference previous test case #1',
            md,
        )

        # If description is excluded by report include flags, re-eval note must also stay excluded
        self.mission.test_description_include_flag = False
        self.mission.save(update_fields=['test_description_include_flag'])
        excluded_data = build_findings_export(self.mission.id, findings_only=True)
        self.assertNotIn('description', excluded_data['findings'][0])

    def test_markdown_renders_supporting_data_when_evidence_excluded(self):
        self.finding_test.test_result_observation_include_flag = False
        self.finding_test.save(update_fields=['test_result_observation_include_flag'])

        with override_settings(MEDIA_ROOT=self.temp_dir.name):
            SupportingData.objects.create(
                test_detail=self.finding_test,
                caption='evidence log',
                include_flag=True,
                test_file=SimpleUploadedFile('evidence.log', b'log'),
            )
            data = build_findings_export(self.mission.id, findings_only=True)

        self.assertNotIn('evidence', data['findings'][0])
        md = render_findings_export(data, 'markdown', findings_only=True)
        self.assertNotIn('### Evidence', md)
        self.assertIn('### Supporting Data', md)
        self.assertIn('- (U//FOUO) `evidence.log`: evidence log', md)


class ExportFindingsCommandAndViewTests(FindingsExportTestBase):
    def test_management_command_stdout_and_file_output(self):
        stdout = io.StringIO()
        call_command('export_findings', str(self.mission.id), stdout=stdout)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(len(payload['findings']), 1)
        self.assertEqual(payload['findings'][0]['title'], 'Exposed SSH Service')

        output_path = os.path.join(self.temp_dir.name, 'findings.csv')
        cmd_out = io.StringIO()
        call_command(
            'export_findings',
            str(self.mission.id),
            '--format',
            'csv',
            '--all-tests',
            '--output',
            output_path,
            stdout=cmd_out,
        )
        with open(output_path, 'r', encoding='utf-8') as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([r['title'] for r in rows], ['TLS Cipher Check', 'Exposed SSH Service'])

    def test_management_command_rejects_missing_mission(self):
        with self.assertRaises(CommandError):
            call_command('export_findings', '999999')

    def test_view_requires_login(self):
        url = reverse('mission-findings-export', kwargs={'mission': self.mission.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])

    def test_view_exports_all_formats_and_validates_inputs(self):
        self.client.login(username='tester', password='password123')
        url = reverse('mission-findings-export', kwargs={'mission': self.mission.id})

        json_resp = self.client.get(url, {'format': 'json'})
        self.assertEqual(json_resp.status_code, 200)
        self.assertIn('application/json', json_resp['Content-Type'])
        self.assertEqual(json_resp['Cache-Control'], 'no-store')
        self.assertIn('Example_Assessment_Q4_{}_findings.json'.format(self.mission.id), json_resp['Content-Disposition'])
        self.assertEqual(len(json.loads(json_resp.content.decode('utf-8'))['findings']), 1)

        md_resp = self.client.get(url, {'format': 'markdown', 'all_tests': '1'})
        self.assertEqual(md_resp.status_code, 200)
        self.assertIn('text/markdown', md_resp['Content-Type'])
        self.assertIn('all_tests.md', md_resp['Content-Disposition'])
        md_body = md_resp.content.decode('utf-8')
        self.assertIn('TLS Cipher Check', md_body)
        self.assertIn('Exposed SSH Service', md_body)

        md_alias_resp = self.client.get(url, {'format': 'md'})
        self.assertEqual(md_alias_resp.status_code, 200)
        self.assertIn('text/markdown', md_alias_resp['Content-Type'])

        csv_resp = self.client.get(url, {'format': 'csv'})
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn('text/csv', csv_resp['Content-Type'])
        self.assertIn('findings.csv', csv_resp['Content-Disposition'])

        bad_resp = self.client.get(url, {'format': 'xml'})
        self.assertEqual(bad_resp.status_code, 400)

        missing_resp = self.client.get(reverse('mission-findings-export', kwargs={'mission': 999999}))
        self.assertEqual(missing_resp.status_code, 404)

    def test_ui_templates_render_export_findings_links(self):
        self.client.login(username='tester', password='password123')
        export_url = reverse('mission-findings-export', kwargs={'mission': self.mission.id})

        list_resp = self.client.get(reverse('missions-list'))
        self.assertEqual(list_resp.status_code, 200)
        list_html = list_resp.content.decode('utf-8')
        self.assertIn(export_url + '?format=json', list_html)
        self.assertIn(export_url + '?format=markdown', list_html)
        self.assertIn(export_url + '?format=csv', list_html)

        tests_resp = self.client.get(reverse('mission-tests', kwargs={'mission': self.mission.id}))
        self.assertEqual(tests_resp.status_code, 200)
        tests_html = tests_resp.content.decode('utf-8')
        self.assertIn(export_url + '?format=json&amp;all_tests=1', tests_html)
