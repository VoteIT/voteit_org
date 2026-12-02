from __future__ import annotations

from django.core.management import BaseCommand

from voteit_org.usage import MeetingUsage
from voteit_org.usage import OrgUsage
from voteit_org.usage import meeting_report
from voteit_org.usage import write_csv
from voteit_org.usage import year_report


class Command(BaseCommand):
    help = (
        "Usage per organisation over a calendar year as CSV, with the suggested "
        "membership tier for the year after."
    )

    def add_arguments(self, parser):
        parser.add_argument("year", type=int)
        parser.add_argument("-o", "--output", help="File to write, default stdout")
        parser.add_argument(
            "--org", type=int, nargs="+", help="Only these organisation pks"
        )
        parser.add_argument(
            "--meetings",
            action="store_true",
            help="One row per meeting instead of per organisation",
        )

    def handle(self, *args, year, output, org, meetings, **options):
        if meetings:
            rows, row_type = meeting_report(year, org), MeetingUsage
        else:
            rows, row_type = year_report(year, org), OrgUsage
        if output:
            with open(output, "w", newline="") as fh:
                write_csv(rows, fh, row_type)
            self.stderr.write(f"Wrote {len(rows)} rows to {output}")
        else:
            write_csv(rows, self.stdout, row_type)
