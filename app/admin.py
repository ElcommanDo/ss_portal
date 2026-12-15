from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from . import models
from .models import CustomUser, TimesheetEntry, Project, Assignement, Timesheet, ProjectCost, Team

admin.site.register([ProjectCost, Assignement, models.KPITemplate, models.KPICategory,  models.KPIFeedback])
from import_export.admin import ImportExportModelAdmin
from .resources import (
    TeamResource,
    CustomUserResource,
    ProjectResource
)
class CustomUserAdmin(UserAdmin, ImportExportModelAdmin):
    # Fields shown in list view
    list_display = ('username', 'full_name', 'role', 'is_active', 'is_staff', 'hide_from_tasks')
    list_filter = ('role', 'is_active', 'is_staff', 'hide_from_tasks')
    search_fields = ('username', 'full_name')
    resource_class = CustomUserResource

    # Fieldsets for editing users
    fieldsets = (
        (None, {'fields': ('username', 'password')}),
        ('Personal Info', {'fields': ('full_name', 'role', 'email', 'team', 'hide_from_tasks')}),
        ('Permissions', {'fields': ('is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions')}),
    )

    # Fieldsets for creating users
    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('username', 'full_name', 'role', 'password1', 'password2', 'is_staff', 'is_active')}
        ),
    )

    ordering = ('username',)

admin.site.register(CustomUser, CustomUserAdmin)

@admin.register(Team)
class TeamAdmin(ImportExportModelAdmin):
    resource_class = TeamResource




@admin.register(Timesheet)
class TimeSheetAdmin(admin.ModelAdmin):
    list_filter = ['date']



@admin.register(TimesheetEntry)
class TimeSheetEntryAdmin(admin.ModelAdmin):
    list_filter = ['work_date']

    

@admin.register(Project)
class ProjectAdmin(ImportExportModelAdmin):
    resource_class = ProjectResource

@admin.register(models.EmployeeKPI)
class EmployeeKPIAdmin(admin.ModelAdmin):
    list_filter = ['employee']

@admin.register(models.Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ('recipient', 'title', 'is_read', 'created_at')
    list_filter = ('is_read',)


@admin.register(models.TaskActivity)
class TaskActivityAdmin(admin.ModelAdmin):
    list_display = ('task', 'kind', 'author', 'created_at')
    list_filter = ('kind',)


@admin.register(models.RescheduleRequest)
class RescheduleRequestAdmin(admin.ModelAdmin):
    list_display = ("task", "requested_by", "approver", "old_end", "new_end", "status", "created_at", "decided_by")
    list_filter = ("status",)
    search_fields = ("task__title", "requested_by__full_name", "approver__full_name", "reason")


@admin.register(models.GoogleCalendarLink)
class GoogleCalendarLinkAdmin(admin.ModelAdmin):
    list_display = ("user", "google_email", "connected_at")
    search_fields = ("user__username", "user__full_name", "google_email")
    exclude = ("refresh_token", "access_token")  # never show OAuth tokens
    readonly_fields = ("user", "google_email", "token_expiry", "connected_at")


@admin.register(models.EmailSettings)
class EmailSettingsAdmin(admin.ModelAdmin):
    list_display = ("email", "sender_name", "is_active", "last_test_ok", "updated_at")
    exclude = ("password_encrypted",)  # set it from the Email Settings page


@admin.register(models.ActivityType)
class ActivityTypeAdmin(admin.ModelAdmin):
    list_display = ("name", "sort_order", "is_active")
    list_editable = ("sort_order", "is_active")


@admin.register(models.TaskComment)
class TaskCommentAdmin(admin.ModelAdmin):
    list_display = ("task", "author", "created_at")
    search_fields = ("body", "task__title")
    raw_id_fields = ("task", "author")
    filter_horizontal = ("mentions",)


@admin.register(models.EvaluationForm)
class EvaluationFormAdmin(admin.ModelAdmin):
    list_display = ("title", "kind", "is_ready", "updated_at")


@admin.register(models.EvaluationCampaign)
class EvaluationCampaignAdmin(admin.ModelAdmin):
    list_display = ("subject", "period", "form", "is_open", "created_at")
    exclude = ("snapshot",)
