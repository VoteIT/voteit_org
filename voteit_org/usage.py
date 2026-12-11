"""
Usage per organisation over a calendar year, and the membership tier it points to.
See https://voteit.se/foreningen/ for the criteria.

Built on voteit.stats: stored rows where the auditlog has been archived, live
from the remaining log, connections and roles otherwise.
"""

from __future__ import annotations

import csv
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from dataclasses import fields
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from typing import IO
from typing import Iterable

from auditlog.models import LogEntry
from django.contrib.auth import get_user_model
from django.db import models
from django.db.models import Q
from django.db.models.functions import TruncDate

from voteit.messaging.models import Connection
from voteit.organisation.models import Organisation
from voteit.stats.archive import meeting_participants
from voteit.stats.archive import meeting_polls
from voteit.stats.archive import meeting_titles
from voteit.stats.archive import meeting_voters
from voteit.stats.archive import meeting_yearly_activity
from voteit.stats.archive import parse_int
from voteit.stats.models import HistoryLog
from voteit.stats.models import MeetingStats
from voteit.stats.models import OrganisationPeriodStats
from voteit_org.models import Membership
from voteit_org.models import MembershipType

SMALL = MembershipType.SMALL
MEDIUM = MembershipType.MEDIUM
LARGE = MembershipType.LARGE


@dataclass(frozen=True)
class TierCriteria:
    # A meeting counts when it had more participants than this
    meeting_min: int = 15
    large_meeting: int = 500
    medium_meetings: int = 5
    large_meetings: int = 10
    medium_days: int = 100
    large_days: int = 250
    medium_users: int = 250
    large_users: int = 500
    medium_required: int = 2
    large_required: int = 1


CRITERIA = TierCriteria()

CRITERIA_LABELS = {
    "medium_meetings": "5+ meetings",
    "medium_meeting": "Meeting over 15",
    "medium_days": "Online > 100 days",
    "medium_users": "> 250 active users",
    "large_meeting": "Meeting over 500",
    "large_meetings": "10+ meetings",
    "large_days": "Online > 250 days",
    "large_users": "> 500 active users",
}


@dataclass
class OrgUsage:
    org_id: int
    title: str
    host: str
    active: bool
    meetings: int = 0
    largest_meeting: int = 0
    online_days: float = 0.0
    active_users: int = 0
    # "stored" when active users come from an archived year row
    users_source: str = "live"
    criteria_met: list[str] = field(default_factory=list)
    suggested_tier: str = SMALL
    # Membership of the year after
    membership_type: str = ""
    membership_tier: str = ""
    mismatch: bool | None = None

    @property
    def criteria_labels(self) -> list[str]:
        return [CRITERIA_LABELS[k] for k in self.criteria_met]

    def as_row(self) -> dict:
        row = asdict(self)
        row["criteria_met"] = " ".join(self.criteria_met)
        return row


@dataclass
class MeetingUsage:
    meeting_id: int
    org_id: int
    title: str
    first_activity: datetime | None
    last_activity: datetime | None
    actions_in_year: int
    actions_total: int
    participants: int
    voters: int
    # "stored" when the row comes from MeetingStats alone
    source: str

    def as_row(self) -> dict:
        return asdict(self)


def classify(
    usage: OrgUsage, criteria: TierCriteria = CRITERIA
) -> tuple[str, list[str]]:
    """
    >>> classify(OrgUsage(1, "", "", True, meetings=5, largest_meeting=16))
    ('medium', ['medium_meetings', 'medium_meeting'])
    >>> classify(OrgUsage(1, "", "", True, largest_meeting=16, online_days=100))
    ('small', ['medium_meeting'])
    >>> classify(OrgUsage(1, "", "", True, largest_meeting=501))
    ('large', ['medium_meeting', 'large_meeting'])
    """
    c = criteria
    checks = {
        "medium_meetings": usage.meetings >= c.medium_meetings,
        "medium_meeting": usage.largest_meeting > c.meeting_min,
        "medium_days": usage.online_days > c.medium_days,
        "medium_users": usage.active_users > c.medium_users,
        "large_meeting": usage.largest_meeting > c.large_meeting,
        "large_meetings": usage.meetings >= c.large_meetings,
        "large_days": usage.online_days > c.large_days,
        "large_users": usage.active_users > c.large_users,
    }
    met = [k for k, v in checks.items() if v]
    if sum(k.startswith("large_") for k in met) >= c.large_required:
        return LARGE, met
    if sum(k.startswith("medium_") for k in met) >= c.medium_required:
        return MEDIUM, met
    return SMALL, met


def year_range(year: int) -> tuple[datetime, datetime]:
    # UTC, the same bounds archive_auditlog uses for its year rows
    return datetime(year, 1, 1, tzinfo=UTC), datetime(year + 1, 1, 1, tzinfo=UTC)


def _org_filter(org_ids: Iterable[int] | None, key: str) -> Q:
    return Q() if org_ids is None else Q(**{f"{key}__in": list(org_ids)})


def main_year(activity: dict[str, int], first: datetime, last: datetime) -> int:
    """
    The year with most logged actions, the earliest on a tie. Without counts,
    stats archived before they were kept, the year of the middle of the meeting.

    >>> main_year({"2024": 3, "2025": 40}, None, None)
    2025
    >>> main_year({"2024": 3, "2025": 3}, None, None)
    2024
    >>> main_year({}, datetime(2024, 12, 1, tzinfo=UTC), datetime(2025, 3, 1, tzinfo=UTC))
    2025
    """
    if activity:
        return int(min(activity, key=lambda y: (-activity[y], y)))
    return (first + (last - first) / 2).year


def meeting_report(
    year: int, org_ids: Iterable[int] | None = None, *, voters: bool = True
) -> list[MeetingUsage]:
    """
    Meetings counted in the year they had most activity, so each meeting counts
    once. Participants are lifetime counts: anyone who ever held the
    participant role.
    """
    start, end = year_range(year)
    org_ids = None if org_ids is None else set(org_ids)
    stored = {
        s.meeting_id: s
        for s in MeetingStats.objects.filter(
            _org_filter(org_ids, "org_id"),
            first_activity__lt=end,
            last_activity__gte=start,
        )
    }
    live_orgs: dict[int, int] = {}
    for m, o in (
        LogEntry.objects.filter(
            timestamp__gte=start, timestamp__lt=end, additional_data__has_key="m"
        )
        .values_list("additional_data__m", "additional_data__o")
        .distinct()
    ):
        meeting_id, org_id = parse_int(m), parse_int(o)
        if meeting_id is None or org_id is None:
            continue
        if org_ids is None or org_id in org_ids:
            live_orgs[meeting_id] = org_id
    live_activity = meeting_yearly_activity(set(live_orgs))
    spans = {
        parse_int(row["meeting"]): row
        for row in LogEntry.objects.filter(additional_data__m__in=set(live_orgs))
        .values(meeting=models.F("additional_data__m"))
        .annotate(first=models.Min("timestamp"), last=models.Max("timestamp"))
    }
    candidates = {}
    for meeting_id in live_orgs.keys() | stored.keys():
        s = stored.get(meeting_id)
        span = spans.get(meeting_id, {})
        # Stored numbers include entries since archived and deleted
        activity = dict(s.yearly_activity) if s else {}
        for y, n in live_activity.get(meeting_id, {}).items():
            activity[y] = max(n, activity.get(y, 0))
        first = min(filter(None, (s and s.first_activity, span.get("first"))))
        last = max(filter(None, (s and s.last_activity, span.get("last"))))
        if main_year(activity, first, last) == year:
            candidates[meeting_id] = (s, activity, first, last)
    live_ids = candidates.keys() & live_orgs.keys()
    participants = meeting_participants(live_ids)
    voter_ids = meeting_voters(meeting_polls(live_ids)) if voters else {}
    titles = meeting_titles(live_ids - stored.keys())
    result = []
    for meeting_id, (s, activity, first, last) in sorted(candidates.items()):
        live = meeting_id in live_ids
        result.append(
            MeetingUsage(
                meeting_id=meeting_id,
                org_id=s.org_id if s else live_orgs[meeting_id],
                title=s.title if s else titles.get(meeting_id, ""),
                first_activity=first,
                last_activity=last,
                actions_in_year=activity.get(str(year), 0),
                actions_total=sum(activity.values()),
                participants=max(
                    len(participants.get(meeting_id, ())),
                    s.unique_participants if s else 0,
                ),
                voters=max(
                    len(voter_ids.get(meeting_id, ())), s.unique_voters if s else 0
                ),
                source="live" if live else "stored",
            )
        )
    return result


def _active_users(year: int, org_ids: set[int] | None) -> dict[int, tuple[int, str]]:
    start, end = year_range(year)
    found = {
        row["organisation_id"]: (row["n"], "live")
        for row in get_user_model()
        .objects.filter(
            _org_filter(org_ids, "organisation_id"),
            pk__in=Connection.objects.filter(
                connected_at__gte=start, connected_at__lt=end
            ).values("user_id"),
            organisation_id__isnull=False,
        )
        .values("organisation_id")
        .annotate(n=models.Count("pk"))
    }
    # Connections may be gone, the archived count was taken while they were there
    for org_id, count in OrganisationPeriodStats.objects.filter(
        _org_filter(org_ids, "org_id"),
        period=OrganisationPeriodStats.YEAR,
        start=start.date(),
    ).values_list("org_id", "unique_online_users"):
        found[org_id] = (count, "stored")
    return found


def _online_time(year: int, org_ids: set[int] | None) -> dict[int, timedelta]:
    """
    Summed from HistoryLog, and from connections on days without one: the job
    may not have run yet, or not at all for older years. Days are UTC, as in the job.
    """
    start, end = year_range(year)
    found = dict(
        HistoryLog.objects.filter(
            _org_filter(org_ids, "org_id"),
            date__gte=start.date(),
            date__lt=end.date(),
        )
        .values("org_id")
        .annotate(total=models.Sum("online_duration"))
        .values_list("org_id", "total")
    )
    # Same as the job: by last_action, the user's current organisation
    connections = (
        Connection.objects.filter(last_action__gte=start, last_action__lt=end)
        .annotate(
            org_id=models.Subquery(
                get_user_model()
                .objects.filter(pk=models.OuterRef("user_id"))
                .values("organisation_id")[:1]
            ),
            day=TruncDate("last_action", tzinfo=UTC),
        )
        .filter(_org_filter(org_ids, "org_id"), org_id__isnull=False)
        .exclude(
            models.Exists(
                HistoryLog.objects.filter(
                    org_id=models.OuterRef("org_id"), date=models.OuterRef("day")
                )
            )
        )
        .values("org_id")
        .annotate(
            total=models.Sum(
                models.F("last_action") - models.F("connected_at"),
                output_field=models.DurationField(),
            )
        )
        .values_list("org_id", "total")
    )
    for org_id, total in connections:
        found[org_id] = found.get(org_id, timedelta()) + total
    return found


def year_report(
    year: int,
    org_ids: Iterable[int] | None = None,
    *,
    criteria: TierCriteria = CRITERIA,
    meetings: list[MeetingUsage] | None = None,
) -> list[OrgUsage]:
    """
    One row per organisation that is active or had any usage during the year.
    The suggestion is compared with the membership of the year after.
    """
    org_ids = None if org_ids is None else set(org_ids)
    if meetings is None:
        meetings = meeting_report(year, org_ids, voters=False)
    users = _active_users(year, org_ids)
    online = _online_time(year, org_ids)
    used = {m.org_id for m in meetings} | set(users) | set(online)
    orgs = Organisation.objects.filter(Q(active=True) | Q(pk__in=used))
    if org_ids is not None:
        orgs = orgs.filter(pk__in=org_ids)
    memberships = {
        m.organisation_id: m
        for m in Membership.objects.filter(year=year + 1).select_related(
            "membership_type"
        )
    }
    sizes: dict[int, list[int]] = {}
    for m in meetings:
        sizes.setdefault(m.org_id, []).append(m.participants)
    result = []
    for org in orgs.order_by("title"):
        org_sizes = sizes.get(org.pk, [])
        user_count, source = users.get(org.pk, (0, "live"))
        usage = OrgUsage(
            org_id=org.pk,
            title=org.title,
            host=org.host or "",
            active=org.active,
            meetings=sum(n > criteria.meeting_min for n in org_sizes),
            largest_meeting=max(org_sizes, default=0),
            online_days=round(online.get(org.pk, timedelta()) / timedelta(days=1), 1),
            active_users=user_count,
            users_source=source,
        )
        usage.suggested_tier, usage.criteria_met = classify(usage, criteria)
        if membership := memberships.get(org.pk):
            mtype = membership.membership_type
            usage.membership_type = mtype.title
            usage.membership_tier = mtype.tier or ""
            if mtype.tier:
                usage.mismatch = mtype.tier != usage.suggested_tier
        result.append(usage)
    return result


def write_csv(rows: list[OrgUsage] | list[MeetingUsage], fh: IO[str], row_type):
    writer = csv.DictWriter(fh, fieldnames=[f.name for f in fields(row_type)])
    writer.writeheader()
    for row in rows:
        writer.writerow(row.as_row())
