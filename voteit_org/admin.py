from __future__ import annotations

import csv

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.template.response import TemplateResponse
from django.urls import path
from django.utils import timezone

from voteit.organisation.models import Organisation
from voteit.organisation.admin import OrganisationAdmin as BaseOrganisationAdmin

from voteit_org.models import ContactInfo
from voteit_org.models import Membership
from voteit_org.models import MembershipType
from voteit_org.usage import CRITERIA
from voteit_org.usage import CRITERIA_LABELS
from voteit_org.usage import MeetingUsage
from voteit_org.usage import OrgUsage
from voteit_org.usage import meeting_report
from voteit_org.usage import write_csv
from voteit_org.usage import year_report


@admin.register(ContactInfo)
class ContactInfoAdmin(admin.ModelAdmin):
    autocomplete_fields = ("organisation", "data_protection_contact")
    ordering = ("organisation__title",)
    list_display = (
        "organisation",
        "generic_email",
        "requires_check",
        "is_active",
        "modified",
    )
    list_filter = (
        "organisation__active",
        "requires_check",
        "organisation__memberships__year",
        "modified",
    )
    search_fields = (
        "organisation__title",
        "text",
    )
    actions = ["download_contacts_csv"]

    @admin.display(boolean=True, description="Org active?")
    def is_active(self, instance: ContactInfo):
        return instance.organisation.active

    @admin.action(description="Ladda ner kontakter som CSV")
    def download_contacts_csv(self, request, queryset):
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            'attachment; filename="kontaktuppgifter_voteit.csv"'
        )
        fieldnames = [
            "organisation__title",
            "generic_email",
            "invoice_email",
            "invoice_info",
            "text",
            "modified",
            "requires_check",
        ]
        writer = csv.DictWriter(response, fieldnames=fieldnames)
        writer.writeheader()  # Custom?
        writer.writerows(x for x in queryset.values(*fieldnames))
        return response


@admin.register(Membership)
class MembershipAdmin(admin.ModelAdmin):
    autocomplete_fields = ("organisation",)
    ordering = ("organisation__title",)
    list_display = (
        "__str__",
        "organisation",
        "year",
        "membership_type",
    )
    list_filter = (
        "year",
        "membership_type",
        "organisation__active",
    )
    search_fields = (
        "organisation__title",
        "text",
    )

    def get_urls(self):
        return [
            path(
                "usage-report/",
                self.admin_site.admin_view(self.usage_report_view),
                name="voteit_org_membership_usage_report",
            ),
            *super().get_urls(),
        ]

    def usage_report_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        year = timezone.now().year - 1
        if (value := request.GET.get("year", "")).isdigit():
            year = int(value)
        export = request.GET.get("format")
        if export == "meetings":
            return _csv_response(
                f"meeting_usage_{year}.csv", meeting_report(year), MeetingUsage
            )
        rows = year_report(year)
        if export == "csv":
            return _csv_response(f"org_usage_{year}.csv", rows, OrgUsage)
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": f"Usage {year}",
            "year": year,
            "rows": rows,
            "criteria": CRITERIA,
            "criteria_labels": CRITERIA_LABELS,
        }
        return TemplateResponse(
            request, "admin/voteit_org/membership/usage_report.html", context
        )


def _csv_response(filename: str, rows, row_type) -> HttpResponse:
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    write_csv(rows, response, row_type)
    return response


@admin.register(MembershipType)
class MembershipTypeAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "price",
        "tier",
        "active",
    )
    list_filter = ("active", "tier")
    search_fields = (
        "title",
        "description",
    )


class MembershipInline(admin.TabularInline):
    model = Membership
    fields = (
        "year",
        "membership_type",
    )
    extra = 1


# Replace existing
admin.site.unregister(Organisation)


@admin.register(Organisation)
class OrganisationAdmin(BaseOrganisationAdmin):
    inlines = [MembershipInline]
