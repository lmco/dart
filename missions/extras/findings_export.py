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
import re

from django.utils.text import normalize_newlines

from missions.extras.helpers.sorters import TestSortingHelper
from missions.models import DARTDynamicSettings, Mission

SUPPORTED_EXPORT_FORMATS = ('json', 'markdown', 'csv')

# Export key -> (TestDetail field, include-flag name checked on both Mission and TestDetail)
TEXT_FIELDS = (
    ('description', 'test_description', 'test_description_include_flag'),
    ('finding', 'findings', 'findings_include_flag'),
    ('evidence', 'test_result_observation', 'test_result_observation_include_flag'),
    ('remediation', 'mitigation', 'mitigation_include_flag'),
)


def _build_description_text(test):
    """Apply the report's re-evaluation reference rule to test_description."""
    description = normalize_newlines(test.test_description or '')
    if test.re_eval_test_case_number:
        reeval_note = 'This is a reevaluation; reference previous test case #{0}'.format(
            test.re_eval_test_case_number
        )
        return '{0}\n\n{1}'.format(reeval_note, description) if description else reeval_note
    return description

CSV_COLUMNS = (
    'classification',
    'classification_short',
    'mission',
    'test_number',
    'title',
    'has_findings',
    'assets',
    'description',
    'finding',
    'evidence',
    'supporting_data',
    'remediation',
)


def normalize_export_format(export_format):
    """Normalize and validate an export format string."""
    normalized = (export_format or '').strip().lower()
    if normalized == 'md':
        normalized = 'markdown'
    if normalized not in SUPPORTED_EXPORT_FORMATS:
        raise ValueError('Unsupported export format: {0}'.format(export_format))
    return normalized


def sanitize_export_filename(name):
    """Sanitize a mission name for safe use inside Content-Disposition filenames."""
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '_', (name or '').strip()).strip('._-')
    return cleaned or 'mission'


def prepend_classification(text, short_legend, fallback_legend=''):
    """Prepend a portion marking to a line of text, matching report markings."""
    marking = (short_legend or fallback_legend or '').strip()
    if marking:
        return '({0}) {1}'.format(marking, text)
    return text


def portion_mark_text(text, short_legend, fallback_legend='', separator='\n'):
    """Apply portion markings to each non-empty line in text."""
    normalized = normalize_newlines(str(text or ''))
    marked_lines = [
        prepend_classification(line, short_legend, fallback_legend)
        for line in normalized.splitlines()
        if line.strip()
    ]
    return separator.join(marked_lines)


def _single_line(text):
    """Collapse internal line breaks and extra whitespace for single-line headings/cells."""
    return ' '.join(normalize_newlines(str(text or '')).split())


def _is_field_included(mission, test, flag_name):
    """Apply the report's two-level include rule (enabled on both Mission and TestDetail)."""
    return bool(getattr(mission, flag_name) and getattr(test, flag_name))


def build_findings_export(mission_id, findings_only=True):
    """Build structured reportable findings (or all reportable tests) for a mission."""
    mission = Mission.objects.get(id=mission_id)
    classification = DARTDynamicSettings.objects.get_as_object().system_classification

    reportable_tests = TestSortingHelper.get_ordered_testdetails(
        mission_id=mission_id,
        reportable_tests_only=True,
    )

    numbered_tests = list(enumerate(reportable_tests, start=1))
    if findings_only:
        numbered_tests = [(idx, test) for idx, test in numbered_tests if test.has_findings]

    items = []
    for report_index, test in numbered_tests:
        item = {
            'test_number': test.test_number or report_index,
            'title': test.test_objective,
            'has_findings': bool(test.has_findings),
        }
        if test.enclave:
            item['enclave'] = test.enclave
        if _is_field_included(mission, test, 'targets_include_flag'):
            item['assets'] = [str(host) for host in test.target_hosts.all().order_by('id')]

        for export_key, model_field, flag_name in TEXT_FIELDS:
            if _is_field_included(mission, test, flag_name):
                if export_key == 'description':
                    item[export_key] = _build_description_text(test)
                else:
                    item[export_key] = normalize_newlines(getattr(test, model_field) or '')

        if mission.supporting_data_include_flag:
            ordered_data = TestSortingHelper.get_ordered_supporting_data(
                test.id,
                reportable_supporting_data_only=True,
            )
            item['supporting_data'] = [
                {
                    'caption': normalize_newlines(data.caption or ''),
                    'file': data.filename(),
                }
                for data in ordered_data
                if data.filename()
            ]

        items.append(item)

    payload = {
        'classification': classification.verbose_legend,
        'classification_short': classification.short_legend,
        'mission': mission.mission_name,
        'findings': items,
    }
    if mission.test_case_identifier:
        payload['test_case_identifier'] = mission.test_case_identifier
    return payload


def render_findings_json(data):
    """Render exported findings payload as formatted JSON."""
    return json.dumps(data, indent=2, default=str) + '\n'


def _append_supporting_data_markdown(lines, supporting_data, short, banner):
    for entry in supporting_data:
        caption = _single_line(entry.get('caption', ''))
        if caption:
            bullet_text = '`{0}`: {1}'.format(entry['file'], caption)
        else:
            bullet_text = '`{0}`'.format(entry['file'])
        lines.append('- {0}'.format(prepend_classification(bullet_text, short, banner)))


def render_findings_markdown(data, findings_only=True):
    """Render exported findings with top/bottom classification banners and portion markings."""
    banner = data['classification']
    short = data['classification_short']
    lines = []

    if banner:
        lines.append('**{0}**'.format(banner))
        lines.append('')

    lines.append('# {0}'.format(prepend_classification(_single_line(data['mission']), short, banner)))
    lines.append('')

    findings = data['findings']
    if not findings:
        empty_msg = 'No reportable findings found.' if findings_only else 'No reportable test cases found.'
        lines.append(prepend_classification(empty_msg, short, banner))
        lines.append('')
    else:
        test_case_identifier = data.get('test_case_identifier', '')
        for index, item in enumerate(findings):
            if index > 0:
                lines.append('---')
                lines.append('')

            if test_case_identifier:
                test_label = 'Test #{0}-{1}'.format(test_case_identifier, item['test_number'])
            else:
                test_label = 'Test #{0}'.format(item['test_number'])
            heading = '{0}: {1}'.format(test_label, _single_line(item['title']))
            lines.append('## {0}'.format(prepend_classification(heading, short, banner)))
            lines.append('')
            lines.append(
                '- **Has Findings:** {0}'.format(
                    prepend_classification('Yes' if item['has_findings'] else 'No', short, banner)
                )
            )
            if item.get('enclave'):
                lines.append(
                    '- **Enclave:** {0}'.format(
                        prepend_classification(_single_line(item['enclave']), short, banner)
                    )
                )
            if 'assets' in item:
                assets_value = ', '.join(item['assets']) if item['assets'] else 'None'
                lines.append('- **Assets:** {0}'.format(prepend_classification(assets_value, short, banner)))
            lines.append('')

            for export_key, label in (
                ('description', 'Description'),
                ('finding', 'Finding'),
                ('evidence', 'Evidence'),
                ('remediation', 'Remediation'),
            ):
                if export_key in item:
                    lines.append('### {0}'.format(label))
                    lines.append('')
                    marked = portion_mark_text(item[export_key], short, banner, separator='\n\n')
                    lines.append(marked if marked else prepend_classification('N/A', short, banner))
                    lines.append('')

                    if export_key == 'evidence' and item.get('supporting_data'):
                        lines.append('**Supporting Data:**')
                        lines.append('')
                        _append_supporting_data_markdown(lines, item['supporting_data'], short, banner)
                        lines.append('')

            if 'evidence' not in item and item.get('supporting_data'):
                lines.append('### Supporting Data')
                lines.append('')
                _append_supporting_data_markdown(lines, item['supporting_data'], short, banner)
                lines.append('')

    if banner:
        lines.append('---')
        lines.append('')
        lines.append('**{0}**'.format(banner))
        lines.append('')

    return '\n'.join(lines)


def _format_supporting_data_csv(supporting_data):
    formatted = []
    for entry in supporting_data:
        caption = _single_line(entry.get('caption', ''))
        if caption:
            formatted.append('{0} ({1})'.format(entry['file'], caption))
        else:
            formatted.append(entry['file'])
    return '; '.join(formatted)


def render_findings_csv(data):
    """Render exported findings as CSV with classification columns on every row."""
    output = io.StringIO(newline='')
    writer = csv.writer(output, lineterminator='\n')
    writer.writerow(CSV_COLUMNS)

    classification = data['classification']
    classification_short = data['classification_short'] or classification
    mission_name = data['mission']

    for item in data['findings']:
        writer.writerow([
            classification,
            classification_short,
            mission_name,
            item['test_number'],
            item['title'],
            item['has_findings'],
            '; '.join(item.get('assets', [])),
            item.get('description', ''),
            item.get('finding', ''),
            item.get('evidence', ''),
            _format_supporting_data_csv(item.get('supporting_data', [])),
            item.get('remediation', ''),
        ])

    return output.getvalue()


def render_findings_export(data, export_format, findings_only=True):
    """Render exported findings dictionary in the requested format."""
    fmt = normalize_export_format(export_format)
    if fmt == 'json':
        return render_findings_json(data)
    if fmt == 'markdown':
        return render_findings_markdown(data, findings_only=findings_only)
    return render_findings_csv(data)
