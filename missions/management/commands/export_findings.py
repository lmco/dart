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

from django.core.management.base import BaseCommand, CommandError

from missions.extras.findings_export import (
    SUPPORTED_EXPORT_FORMATS,
    build_findings_export,
    render_findings_export,
)
from missions.models import Mission


class Command(BaseCommand):
    help = 'Export reportable findings for a mission as JSON, Markdown, or CSV'

    def add_arguments(self, parser):
        parser.add_argument('mission_id', type=int, help='ID of the mission to export')
        parser.add_argument(
            '--format',
            choices=SUPPORTED_EXPORT_FORMATS,
            default='json',
            help='Export format (default: json)',
        )
        parser.add_argument(
            '--all-tests',
            action='store_true',
            help='Include all reportable test cases, even those without findings',
        )
        parser.add_argument(
            '--output',
            help='Output file path (defaults to stdout)',
        )

    def handle(self, *args, **options):
        mission_id = options['mission_id']
        export_format = options['format']
        findings_only = not options['all_tests']
        output_path = options['output']

        try:
            data = build_findings_export(mission_id, findings_only=findings_only)
        except Mission.DoesNotExist:
            raise CommandError('Mission with id {0} does not exist.'.format(mission_id))

        rendered = render_findings_export(data, export_format, findings_only=findings_only)

        if output_path:
            try:
                with open(output_path, 'w', encoding='utf-8', newline='') as output_file:
                    output_file.write(rendered)
            except OSError as exc:
                raise CommandError('Unable to write output file {0}: {1}'.format(output_path, exc))
            self.stdout.write(
                'Exported {0} item(s) to {1} ({2}).'.format(
                    len(data['findings']),
                    output_path,
                    export_format,
                )
            )
        else:
            self.stdout.write(rendered, ending='')
