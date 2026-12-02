from __future__ import annotations


from django.core.management import BaseCommand
from django.db import transaction

from voteit.organisation.models import Organisation
from voteit_org.models import MembershipType
from voteit_org.usage import year_report


class Command(BaseCommand):
    help = "Create memberships"

    def add_arguments(self, parser):
        parser.add_argument("year", help="Year, as YYYY")
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument(
            "--mem",
            help="Membership type, specified as primary key or title",
        )
        source.add_argument(
            "--from-usage",
            action="store_true",
            help="Pick the active type with the tier suggested by the year before's usage",
        )
        parser.add_argument(
            "--commit", help="Save result", default=False, action="store_true"
        )

    def handle(self, *args, **options):
        year = options["year"]
        int(year)  # Just to make sure
        assert len(year) == 4
        orgs_qs = Organisation.objects.filter(active=True)
        if exclude_count := orgs_qs.filter(memberships__year=year).count():
            self.stdout.write(f"Skippar {exclude_count} som redan var skapade")
        orgs_qs = orgs_qs.exclude(memberships__year=year)
        if options["from_usage"]:
            types = self.types_from_usage(int(year), orgs_qs)
        else:
            try:
                membership = MembershipType.objects.get(pk=int(options["mem"]))
            except ValueError:
                membership = MembershipType.objects.filter(
                    title__iexact=options["mem"]
                ).first()
            if not membership:
                exit("Membership not found")
            self.stdout.write(f"Skapar medlemskap '{membership}' för året {year}")
            types = {org.pk: membership for org in orgs_qs}
        if create_count := orgs_qs.count():
            with transaction.atomic(durable=True):
                self.stdout.write(
                    self.style.SUCCESS(f"{create_count} kommer skapas...")
                )
                for org in orgs_qs:
                    org.memberships.create(year=year, membership_type=types[org.pk])
                if options.get("commit"):
                    self.stdout.write(self.style.SUCCESS("All done, saving"))
                else:
                    self.stdout.write(
                        self.style.WARNING("DRY-RUN: Specify --commit to save")
                    )
                    transaction.set_rollback(True)
        else:
            self.stdout.write(
                self.style.WARNING("Inga organisationer behövde uppdateras för året")
            )

    def types_from_usage(self, year: int, orgs_qs) -> dict[int, MembershipType]:
        by_tier: dict[str, MembershipType] = {}
        for mtype in MembershipType.objects.filter(active=True, tier__isnull=False):
            if mtype.tier in by_tier:
                exit(f"Flera aktiva medlemskapstyper har nivån '{mtype.tier}'")
            by_tier[mtype.tier] = mtype
        self.stdout.write(
            f"Skapar medlemskap för året {year} utifrån användningen {year - 1}"
        )
        types = {}
        for usage in year_report(year - 1, orgs_qs.values_list("pk", flat=True)):
            if (mtype := by_tier.get(usage.suggested_tier)) is None:
                exit(f"Ingen aktiv medlemskapstyp har nivån '{usage.suggested_tier}'")
            types[usage.org_id] = mtype
            self.stdout.write(f"  {usage.title}: {mtype}")
        return types
