import csv
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from voteit.meeting.models import Meeting
from voteit.meeting.roles import ROLE_PARTICIPANT
from voteit.messaging.models import Connection
from voteit.organisation.models import Organisation
from voteit.stats.models import HistoryLog
from voteit.stats.models import MeetingStats
from voteit.stats.models import OrganisationPeriodStats
from voteit_org.models import Membership
from voteit_org.models import MembershipType
from voteit_org.usage import LARGE
from voteit_org.usage import MEDIUM
from voteit_org.usage import SMALL
from voteit_org.usage import OrgUsage
from voteit_org.usage import classify
from voteit_org.usage import meeting_report
from voteit_org.usage import year_report

User = get_user_model()


def usage(**kwargs) -> OrgUsage:
    return OrgUsage(org_id=1, title="", host="", active=True, **kwargs)


class ClassifyTests(TestCase):
    def test_small_by_default(self):
        self.assertEqual(classify(usage()), (SMALL, []))

    def test_meeting_boundaries(self):
        self.assertEqual(classify(usage(largest_meeting=15))[1], [])
        self.assertEqual(classify(usage(largest_meeting=16))[1], ["medium_meeting"])
        self.assertEqual(classify(usage(largest_meeting=500))[0], SMALL)
        self.assertEqual(classify(usage(largest_meeting=501))[0], LARGE)

    def test_one_medium_criterion_is_small(self):
        self.assertEqual(classify(usage(active_users=251))[0], SMALL)
        self.assertEqual(classify(usage(online_days=100.1))[0], SMALL)

    def test_two_medium_criteria(self):
        self.assertEqual(classify(usage(active_users=251, online_days=101))[0], MEDIUM)
        self.assertEqual(classify(usage(meetings=5, largest_meeting=16))[0], MEDIUM)
        self.assertEqual(classify(usage(meetings=4, largest_meeting=16))[0], SMALL)

    def test_any_large_criterion(self):
        for kwargs in (
            {"meetings": 10},
            {"online_days": 250.1},
            {"active_users": 501},
        ):
            with self.subTest(**kwargs):
                self.assertEqual(classify(usage(**kwargs))[0], LARGE)


class ReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.year = timezone.now().year
        cls.start = datetime(cls.year, 1, 1, tzinfo=UTC)
        cls.org = Organisation.objects.create(title="Live org", host="live.test")
        cls.archived_org = Organisation.objects.create(
            title="Archived org", host="archived.test", active=False
        )
        cls.idle_org = Organisation.objects.create(title="Idle org", host="idle.test")
        Organisation.objects.create(title="Gone org", active=False)
        cls.meeting = Meeting.objects.create(title="Big", organisation=cls.org)
        cls.users = [
            User.objects.create(username=f"u{i}", organisation=cls.org)
            for i in range(16)
        ]
        # Logged now, so the meeting has activity this year
        for user in cls.users:
            cls.meeting.add_roles(user, ROLE_PARTICIPANT)
        cls.small_meeting = Meeting.objects.create(title="Small", organisation=cls.org)
        cls.small_meeting.add_roles(cls.users[0], ROLE_PARTICIPANT)
        # Archived, the meeting itself is gone
        MeetingStats.objects.create(
            meeting_id=99999,
            org=cls.archived_org,
            title="Archived",
            first_activity=cls.start - timedelta(days=10),
            last_activity=cls.start + timedelta(days=10),
            unique_participants=600,
            unique_voters=400,
        )
        MeetingStats.objects.create(
            meeting_id=99998,
            org=cls.archived_org,
            title="Last year",
            first_activity=cls.start - timedelta(days=30),
            last_activity=cls.start - timedelta(days=20),
            unique_participants=1000,
        )
        # Mostly last year
        MeetingStats.objects.create(
            meeting_id=99997,
            org=cls.idle_org,
            title="Spilled over",
            first_activity=cls.start - timedelta(days=60),
            last_activity=cls.start + timedelta(days=300),
            unique_participants=900,
            yearly_activity={str(cls.year - 1): 100, str(cls.year): 1},
        )
        # Days span more than 24h, the old tools dropped those
        HistoryLog.objects.create(
            org=cls.org,
            date=date(cls.year, 2, 1),
            online_duration=timedelta(days=60, hours=12),
        )
        HistoryLog.objects.create(
            org=cls.org, date=date(cls.year, 3, 1), online_duration=timedelta(days=41)
        )
        HistoryLog.objects.create(
            org=cls.org,
            date=date(cls.year - 1, 12, 31),
            online_duration=timedelta(days=500),
        )
        Connection.objects.create(user_id=cls.users[0].pk, connected_at=cls.start)
        Connection.objects.create(
            user_id=cls.users[0].pk, connected_at=cls.start + timedelta(days=1)
        )
        Connection.objects.create(user_id=cls.users[1].pk, connected_at=cls.start)
        Connection.objects.create(
            user_id=cls.users[2].pk, connected_at=cls.start - timedelta(seconds=1)
        )
        OrganisationPeriodStats.objects.create(
            org=cls.archived_org,
            period=OrganisationPeriodStats.YEAR,
            start=cls.start.date(),
            unique_online_users=42,
        )
        medium = MembershipType.objects.create(title="Mellan", price=20000, tier=MEDIUM)
        untiered = MembershipType.objects.create(title="Gammal", price=1)
        Membership.objects.create(
            organisation=cls.org, year=cls.year + 1, membership_type=medium
        )
        Membership.objects.create(
            organisation=cls.archived_org,
            year=cls.year + 1,
            membership_type=untiered,
        )

    def report(self, **kwargs) -> dict[str, OrgUsage]:
        return {row.title: row for row in year_report(self.year, **kwargs)}

    def test_meetings(self):
        found = {m.meeting_id: m for m in meeting_report(self.year)}
        self.assertEqual(set(found), {self.meeting.pk, self.small_meeting.pk, 99999})
        self.assertEqual(found[self.meeting.pk].participants, 16)
        self.assertEqual(found[self.meeting.pk].source, "live")
        self.assertEqual(found[self.small_meeting.pk].participants, 1)
        self.assertEqual(found[99999].participants, 600)
        self.assertEqual(found[99999].source, "stored")

    def test_meeting_counted_in_main_year(self):
        last_year = {m.meeting_id: m for m in meeting_report(self.year - 1)}
        self.assertEqual(set(last_year), {99997, 99998})
        self.assertEqual(last_year[99997].actions_in_year, 100)
        self.assertEqual(last_year[99997].actions_total, 101)
        self.assertEqual(self.report()["Idle org"].meetings, 0)

    def test_live_activity_merged_with_stored(self):
        # The live meeting was archived earlier, mostly last year
        MeetingStats.objects.create(
            meeting_id=self.meeting.pk,
            org=self.org,
            title="Big",
            first_activity=self.start - timedelta(days=60),
            last_activity=self.start,
            unique_participants=20,
            yearly_activity={str(self.year - 1): 10000},
        )
        self.assertNotIn(
            self.meeting.pk, {m.meeting_id for m in meeting_report(self.year)}
        )
        found = {m.meeting_id: m for m in meeting_report(self.year - 1)}
        self.assertEqual(found[self.meeting.pk].participants, 20)

    def test_live_org(self):
        row = self.report()["Live org"]
        self.assertEqual(row.meetings, 1)
        self.assertEqual(row.largest_meeting, 16)
        self.assertEqual(row.online_days, 101.5)
        self.assertEqual(row.active_users, 2)
        self.assertEqual(row.users_source, "live")
        self.assertEqual(row.criteria_met, ["medium_meeting", "medium_days"])
        self.assertEqual(row.suggested_tier, MEDIUM)
        self.assertEqual(row.membership_type, "Mellan")
        self.assertIs(row.mismatch, False)

    def test_online_time_from_connections_without_history_log(self):
        def connect(day: datetime, hours: int):
            Connection.objects.create(
                user_id=self.users[3].pk,
                connected_at=day,
                last_action=day + timedelta(hours=hours),
            )

        # Covered by the HistoryLog row, not counted twice
        connect(datetime(self.year, 2, 1, 8, tzinfo=UTC), 5)
        # No job run that day
        connect(datetime(self.year, 2, 2, 8, tzinfo=UTC), 12)
        connect(datetime(self.year, 2, 3, 8, tzinfo=UTC), 24)
        row = self.report()["Live org"]
        self.assertEqual(row.online_days, 103.0)

    def test_archived_org(self):
        row = self.report()["Archived org"]
        self.assertEqual(row.largest_meeting, 600)
        self.assertEqual(row.active_users, 42)
        self.assertEqual(row.users_source, "stored")
        self.assertEqual(row.suggested_tier, LARGE)
        # Unknown without a tier on the type
        self.assertIsNone(row.mismatch)

    def test_includes_active_or_used(self):
        rows = self.report()
        self.assertEqual(set(rows), {"Live org", "Archived org", "Idle org"})
        self.assertEqual(rows["Idle org"].suggested_tier, SMALL)
        self.assertIsNone(rows["Idle org"].mismatch)

    def test_org_filter(self):
        self.assertEqual(set(self.report(org_ids=[self.org.pk])), {"Live org"})

    def test_command(self):
        out = StringIO()
        call_command("org_usage_report", str(self.year), stdout=out)
        rows = {r["title"]: r for r in csv.DictReader(StringIO(out.getvalue()))}
        self.assertEqual(rows["Live org"]["suggested_tier"], MEDIUM)
        self.assertEqual(rows["Live org"]["criteria_met"], "medium_meeting medium_days")
        out = StringIO()
        call_command("org_usage_report", str(self.year), "--meetings", stdout=out)
        rows = list(csv.DictReader(StringIO(out.getvalue())))
        self.assertEqual(len(rows), 3)

    def test_admin_view(self):
        url = reverse("admin:voteit_org_membership_usage_report")
        staff = User.objects.create(username="staff", is_staff=True, is_superuser=True)
        self.client.force_login(staff)
        response = self.client.get(url, {"year": self.year})
        self.assertContains(response, "Live org")
        self.assertContains(response, "Online &gt; 100 days")
        response = self.client.get(url, {"year": self.year, "format": "csv"})
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertIn(f"org_usage_{self.year}.csv", response["Content-Disposition"])
        self.assertIn("Archived org", response.content.decode())
        response = self.client.get(url, {"year": self.year, "format": "meetings"})
        self.assertIn("Archived", response.content.decode())

    def test_admin_view_requires_staff(self):
        url = reverse("admin:voteit_org_membership_usage_report")
        self.client.force_login(User.objects.create(username="nobody"))
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)


# The command uses a durable transaction
class CreateMembershipsFromUsageTests(TransactionTestCase):
    def setUp(self):
        self.year = timezone.now().year
        self.small = MembershipType.objects.create(title="Liten", price=1, tier=SMALL)
        self.large = MembershipType.objects.create(title="Stor", price=3, tier=LARGE)
        self.busy = Organisation.objects.create(title="Busy", host="busy.test")
        self.quiet = Organisation.objects.create(title="Quiet", host="quiet.test")
        MeetingStats.objects.create(
            meeting_id=99999,
            org=self.busy,
            title="Huge",
            first_activity=datetime(self.year - 1, 5, 1, tzinfo=UTC),
            last_activity=datetime(self.year - 1, 5, 2, tzinfo=UTC),
            unique_participants=501,
        )

    def run_command(self, *args) -> str:
        out = StringIO()
        call_command(
            "create_memberships", str(self.year), "--from-usage", *args, stdout=out
        )
        return out.getvalue()

    def test_dry_run(self):
        out = self.run_command()
        self.assertIn("Busy: Stor", out)
        self.assertIn("Quiet: Liten", out)
        self.assertFalse(Membership.objects.exists())

    def test_commit(self):
        self.run_command("--commit")
        self.assertEqual(
            dict(
                Membership.objects.filter(year=self.year).values_list(
                    "organisation__title", "membership_type__title"
                )
            ),
            {"Busy": "Stor", "Quiet": "Liten"},
        )

    def test_missing_tier(self):
        self.small.delete()
        with self.assertRaises(SystemExit):
            self.run_command()
