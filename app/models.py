from django.db import models
from django.contrib.auth.models import BaseUserManager,PermissionsMixin, AbstractBaseUser, PermissionsMixin
from django.conf import settings
from django.core.validators import MinValueValidator, MaxValueValidator
from decimal import Decimal

class CustomUserManager(BaseUserManager):
    def create_user(self, username, password=None, **extra_fields):
        if not username:
            raise ValueError("Users must have a username")
        user = self.model(username=username, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, username, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        return self.create_user(username, password, **extra_fields)



class Team(models.Model):
    TITLES = [
        ('Infra_Team', 'Infra_Team'),
        ('Maximo_Functional', 'Maximo_Functional'),
        ('Maximo_Technical', 'Maximo_Technical'),
        ('PMO', 'PMO'),
        ('SDM', 'SDM'),
        ('Top_mgmt', 'Top_mgmt'),
        
        
    ]
    title = models.CharField(max_length=100, choices=TITLES)
    team_lead = models.CharField(max_length=220, null=True)



class CustomUser(AbstractBaseUser, PermissionsMixin):
    ROLE_CHOICES = [
        ('admin', 'Administrator'),
        ('developer', 'Developer'),
        ('sales', 'Sales'),
        ('ceo', 'CEO '),
        ('project-manager', 'Project Manager'),        
        ('leader', 'Leader'),
        ('top-manager', 'Top Manager'),        
        ('delivery-manager', 'Delivery Manager'),        
        ('engineer', 'Engineer'),
        ('maximo-manager', 'Maximo Manager'),

    ]

    # Roles that see/act on everyone (admin + top management level).
    FULL_ACCESS_ROLES = ('admin', 'maximo-manager', 'top-manager', 'delivery-manager',
                         'project-manager', 'ceo')

    username = models.CharField(max_length=150, unique=True)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    full_name = models.CharField( max_length=220, default='User')
    team = models.ForeignKey(Team, on_delete=models.SET_NULL,
                              null=True, blank=True, related_name="employees")
    objects = CustomUserManager()
    date_joined = models.DateTimeField(auto_now_add=True)
    email = models.EmailField(null=True, blank=True)
    hide_from_tasks = models.BooleanField(
        default=False,
        help_text="Hide this person from task assignment pickers and task-count lists",
    )

    USERNAME_FIELD = 'username'
    REQUIRED_FIELDS = ['role']

    def __str__(self):
        return self.username

    def save(self, *args, **kwargs):
        if self.role in ['admin', 'maximo-manager', 'project-manager', 'ceo', 'top-manager', 'delivery-manager', 'leader']:
            self.is_staff = True
        return super().save(*args, **kwargs)
    
    class Meta:
        ordering = ('-date_joined',)
    
    

class Project(models.Model):
    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    is_public = models.BooleanField(default=False)
    created_by = models.ForeignKey(CustomUser, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name
    
    class Meta:
        ordering = ['name']
        verbose_name_plural = "Projects"

class employeeProfile(models.Model):
    user = models.OneToOneField(CustomUser, related_name='profile', on_delete=models.CASCADE)
    job_title = models.CharField(max_length=220, default='Smart System Engineer')
    image = models.ImageField(upload_to='emp_images', null=True, blank=True)
    phone = models.CharField(max_length=18, default='01xxxxxxxxxx')
    bio = models.TextField(default=' ')
    linkedin = models.URLField(default='https://Example.linkedin.com/profile')
    cv = models.FileField(upload_to="CVs", null=True, blank=True)
    skills = models.JSONField(default=list, blank=True, null=True)   # This stores the extracted skills
    cv_uploaded_at = models.DateTimeField(null=True, blank=True)    

class Skill(models.Model):
    title = models.CharField(max_length=220)
    level = models.IntegerField(validators=[MinValueValidator(0), MaxValueValidator(100)])

class Certificate(models.Model):
    profile = models.ForeignKey(employeeProfile, on_delete=models.CASCADE, related_name='certificates')
    certificate_title = models.CharField(max_length=220)
    obtain_date = models.DateField()
    description = models.TextField(default=' ')


class Experience(models.Model):
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    still_in_work = models.BooleanField(default=False)
    title = models.CharField(max_length=220)
    description = models.TextField(default=' ')

    
class Vacation(models.Model):
    user = models.ForeignKey(CustomUser, on_delete=models.CASCADE)
    date = models.DateField()
    reason = models.TextField(default=' ')
    duration = models.IntegerField()
    status = models.CharField( max_length=13, choices=(
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('cancelled', 'Cancelled'),
        
          
    ))



class Timesheet(models.Model):
    user = models.ForeignKey(CustomUser, on_delete=models.CASCADE)
    date = models.DateField() 
    
    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'date'], 
                name='unique_user_date_timesheet'
            )
        ]
        ordering = ['date'] 

    def __str__(self):
        return f"{self.user.username} - {self.date}"


class ActivityType(models.Model):
    """What kind of work a timesheet entry is (Delivery, Analysis, Testing...). Edited by admins."""
    name = models.CharField(max_length=60, unique=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True, help_text="Inactive types are hidden from the pickers")

    class Meta:
        ordering = ['sort_order', 'name']

    def __str__(self):
        return self.name


class TimesheetEntry(models.Model):
    activity_type = models.ForeignKey(ActivityType, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='entries', verbose_name="Activity Type")
    task_type = models.CharField(max_length=20,
        choices=(("Delivery","Delivery"), ("Pre-Sale", "Pre-Sale"), ("study", "Study / Training")), default="Delivery")

    title = models.CharField(max_length=200, blank=True, default='', help_text="Short title for this timesheet entry")

    task = models.ForeignKey(
        'Assignement',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='timesheet_entries',
        verbose_name="Linked Task",
        help_text="Optional: link this entry to one of your assigned tasks"
    )

    user = models.ForeignKey(
        CustomUser, 
        on_delete=models.CASCADE, 
        related_name='timesheets',
        verbose_name="Assigned By/User"
    )
    
    project = models.ForeignKey(
        Project, 
        on_delete=models.PROTECT,
        related_name='entries'
    )
    
    task_description = models.TextField()
    
    hours = models.DecimalField(
        max_digits=5, 
        decimal_places=2,
        validators=[MinValueValidator(0.01)],
        help_text="Hours must be greater than zero."
    )
    
    work_date = models.DateField() 
    time_sheet = models.ForeignKey(Timesheet, on_delete=models.CASCADE,
                                    null=True, related_name='tasks') 
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_scheduled = models.BooleanField(default=False)
    time_start = models.TimeField(null=True, blank=True)
    time_end = models.TimeField(null=True, blank=True)
    onsite_abroad = models.BooleanField(default=False)
    onsite_Egypt = models.BooleanField(default=False)
    
    def __str__(self):
        return f"{self.user.username} - {self.project.name} on {self.work_date}"
        
    class Meta:
        ordering = ['-work_date', '-created_at']
        verbose_name = "Timesheet Entry"
        verbose_name_plural = "Timesheet Entries"
   

class ProjectCost(models.Model):
    amount = models.DecimalField(decimal_places=2, max_digits=11)
    cost_type = models.CharField(max_length=60)
    user = models.ForeignKey(CustomUser, on_delete=models.PROTECT)
    project = models.ForeignKey(Project, on_delete=models.PROTECT)
    notes = models.TextField(default='')
    currency = models.CharField(max_length=5)

    

class Assignement(models.Model):
    """A Task (formerly "Mission"): work assigned by a manager/leader/admin to an employee."""

    STATUS_CHOICES = [
        # Stored values are kept as-is (old rows, mobile app); only the labels changed.
        ('Assigned', 'New'),
        ('InProgress', 'In Progress'),
        ('Completed', 'Complete'),
        ('Cancelled', 'Cancelled'),
        ('Pending', 'Pending'),
        ('Closed', 'Closed'),
        ('Reopened', 'Reopen'),
    ]

    employee = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="my_assignements",
                                 verbose_name="Assigned To")
    team = models.ForeignKey(Team, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name="tasks",
                             help_text="Set when the task was sent to a whole team (it lands with the team leader)")
    title = models.CharField(max_length=200, blank=True, default='', help_text="Short task title")
    body = models.TextField()
    priority = models.CharField(max_length=8)
    project = models.ForeignKey(Project, null=True, blank=True, on_delete=models.PROTECT)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='Assigned')
    is_task = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(CustomUser, on_delete=models.CASCADE,
                                   related_name="created_assignements", verbose_name="Created By")
    deadline = models.DateTimeField()

    # --- Task-sheet planning/tracking fields ---
    start_plan_date = models.DateField(null=True, blank=True, verbose_name="Planned Start")
    end_plan_date = models.DateField(null=True, blank=True, verbose_name="Planned Finish")
    actual_start_date = models.DateField(null=True, blank=True, help_text="Set automatically when work starts (status -> In Progress)")
    actual_end_date = models.DateField(null=True, blank=True, help_text="Set automatically when marked Completed")

    closed_by = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="closed_assignements",
                                   help_text="Only the task's creator (or an admin) can close it")
    closed_at = models.DateTimeField(null=True, blank=True)
    distributed_by = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name="distributed_assignements",
                                       verbose_name="Distributed By",
                                       help_text="Team leader who handed this task to the current assignee")
    is_tentative = models.BooleanField(default=False, verbose_name="Tentative",
                                       help_text="The planned dates are provisional and may change")
    google_event_id = models.CharField(max_length=255, blank=True, default='',
                                       help_text="Google Calendar event created when the task was started")
    google_event_user = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name="+", help_text="Whose calendar holds google_event_id")

    OPEN_STATUSES = ('Assigned', 'InProgress', 'Reopened', 'Pending')

    class Meta:
        ordering = ['-deadline']

    def __str__(self):
        return self.title or f"Task #{self.pk}"

    @property
    def display_title(self):
        return self.title or (self.body[:60] if self.body else f"Task #{self.pk}")


class TaskActivity(models.Model):
    """History log on a task: reopen feedback, reschedules, team routing."""

    KIND_CHOICES = [
        ('created', 'Created'),
        ('reopen', 'Reopened'),
        ('reschedule', 'Rescheduled'),
        ('routed', 'Routed to team leader'),
        ('distributed', 'Distributed'),
        ('status', 'Status changed'),
        ('timesheet', 'Timesheet logged'),
        ('edit', 'Edited'),
        ('reschedule_request', 'Reschedule requested'),
        ('reschedule_rejected', 'Reschedule rejected'),
        ('closed', 'Closed'),
        ('tentative', 'Tentative changed'),
        ('calendar', 'Google Calendar'),
        ('comment', 'Comment'),
    ]

    task = models.ForeignKey(Assignement, on_delete=models.CASCADE, related_name="activities")
    author = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, related_name="task_activities")
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    message = models.TextField(blank=True, default='')
    old_value = models.CharField(max_length=100, blank=True, default='')
    new_value = models.CharField(max_length=100, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = "Task Activities"


class TaskComment(models.Model):
    """A message in a task's chat. @username mentions notify (and e-mail) that person."""

    task = models.ForeignKey(Assignement, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, related_name="task_comments")
    body = models.TextField()
    mentions = models.ManyToManyField(CustomUser, blank=True, related_name="task_mentions")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Comment #{self.pk} on task #{self.task_id}"


class RescheduleRequest(models.Model):
    """
    An assignee asks to move a task's planned dates. The approver is the team
    leader who distributed the task (if any), otherwise the task's creator.
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('cancelled', 'Cancelled'),
    ]

    task = models.ForeignKey(Assignement, on_delete=models.CASCADE, related_name="reschedule_requests")
    requested_by = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="reschedule_requests_made")
    approver = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="reschedule_requests_to_decide")
    old_start = models.DateField(null=True, blank=True)
    old_end = models.DateField(null=True, blank=True)
    new_start = models.DateField(null=True, blank=True)
    new_end = models.DateField()
    reason = models.TextField()
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='pending')
    decided_by = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="reschedule_requests_decided")
    decision_note = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Reschedule #{self.pk} for task #{self.task_id} ({self.status})"


class EmailSettings(models.Model):
    """
    The account the portal sends e-mail from (one row). Set from the
    "Email Settings" page; when inactive or missing, config/settings.py is used.
    The app password is stored encrypted (see app/mail_settings.py).
    """
    sender_name = models.CharField(max_length=120, default="SmartSystem Portal")
    email = models.EmailField(help_text="Gmail address that sends the portal e-mails")
    password_encrypted = models.TextField(blank=True, default='')
    host = models.CharField(max_length=255, default="smtp.gmail.com")
    port = models.PositiveIntegerField(default=587)
    use_tls = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True, help_text="Send portal e-mails through this account")
    updated_by = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)
    last_test_at = models.DateTimeField(null=True, blank=True)
    last_test_ok = models.BooleanField(null=True, blank=True)
    last_test_error = models.TextField(blank=True, default='')

    class Meta:
        verbose_name = "Email settings"
        verbose_name_plural = "Email settings"

    def __str__(self):
        return f"{self.sender_name} <{self.email}>"


class GoogleCalendarLink(models.Model):
    """A user's connected Google account (any Google e-mail they choose) for Calendar events."""

    user = models.OneToOneField(CustomUser, on_delete=models.CASCADE, related_name="google_calendar")
    google_email = models.EmailField()
    refresh_token = models.TextField()
    access_token = models.TextField(blank=True, default='')
    token_expiry = models.DateTimeField(null=True, blank=True)
    calendar_id = models.CharField(max_length=255, default='primary')
    connected_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.username} → {self.google_email}"


class Notification(models.Model):
    """In-app notification (web bell + mobile API)."""

    recipient = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name="notifications")
    title = models.CharField(max_length=200)
    message = models.TextField(blank=True, default='')
    url = models.CharField(max_length=300, blank=True, default='')
    task = models.ForeignKey(Assignement, on_delete=models.CASCADE, null=True, blank=True,
                             related_name="notifications")
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.recipient.username}: {self.title}"

class KPICategory(models.Model):
    name = models.CharField(max_length=100, unique=True)  # e.g., 'Project/Services Based KPIs', 'Personal KPIs', 'Business Contribution KPIs'
    
    def __str__(self):
        return self.name

    class Meta:
        verbose_name_plural = "KPI Categories"
        ordering = ['name']


class KPITemplate(models.Model):
    SOURCE = [
       ('Infra_Team', 'Infra_Team'),
        ('Maximo_Functional', 'Maximo_Functional'),
        ('Maximo_Technical', 'Maximo_Technical'),
        ('PMO', 'PMO'),
        ('SDM', 'SDM'),
        ('Top_mgmt', 'Top_mgmt'),
        ('General', 'General'),
        ('Leader', 'Leader')
              ]
    source = models.CharField(max_length=50, choices=SOURCE, default='General')
    category = models.ForeignKey(KPICategory, on_delete=models.PROTECT, related_name='kpis')
    description = models.TextField()
    way_of_measure = models.TextField(help_text="Describe how the grade is measured, e.g., '(Fulfilled=10, Conflict in one=6, two=0)'")
    default_grade = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('10.00'), validators=[MinValueValidator(0)])
    max_grade = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('10.00'), help_text="Maximum possible grade (can be >10 for overachievement)")
    weight = models.DecimalField(max_digits=5, decimal_places=2, validators=[MinValueValidator(0)], help_text="Weight in percentage, e.g., 12.00 for 12%")
    notes = models.TextField(blank=True)
    
    def __str__(self):
        return f"{self.description[:50]}... ({self.weight}%)"

    class Meta:
        ordering = ['category', 'description']
        verbose_name_plural = "KPI Templates"


class EmployeeKPI(models.Model):
    QUARTER_MONTH_CHOICES = [
        (3, '31/3 (Q1 End)'),
        (6, '30/6 (Q2 End)'),
        (9, '30/9 (Q3 End)'),
        (12, '31/12 (Q4 End)'),
    ]

    employee = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name='kpis')
    kpi_template = models.ForeignKey(KPITemplate, on_delete=models.CASCADE)
    grade = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('10.00'), validators=[MinValueValidator(0)])
    score = models.DecimalField(max_digits=5, decimal_places=2, blank=True)
    notes = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    year = models.PositiveIntegerField()
    month = models.PositiveIntegerField(null=True, blank=True) 
    quarter_month = models.PositiveIntegerField(choices=QUARTER_MONTH_CHOICES, null=True, blank=True)

    def save(self, *args, **kwargs):
        self.score = (self.grade / Decimal('10')) * self.kpi_template.weight
        super().save(*args, **kwargs)
    
    class Meta:
        ordering = ['-year', '-quarter_month', '-kpi_template__category', 'kpi_template']
        verbose_name_plural = "Employee KPIs"




class KPIFeedback(models.Model):
    FEEDBACK_TYPE_CHOICES = [
        ('complaint', 'Complaint'),
        ('issue', 'Issue'),
        ('conflict', 'Conflict'),
        ('breach', 'Breach'),
        ('lead', 'Lead Generated'),  # For business KPIs
        ('idea', 'Idea Submitted'),
    ]
    
    employee = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name='kpi_feedback')
    kpi_template = models.ForeignKey(KPITemplate, on_delete=models.PROTECT, null=True, blank=True, help_text="Link to specific KPI if applicable")
    feedback_type = models.CharField(max_length=20, choices=FEEDBACK_TYPE_CHOICES)
    description = models.TextField()
    date = models.DateField()
    value = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'), help_text="Numeric value, e.g., 1 for one complaint, or 15 for qualified lead")
    created_by = models.ForeignKey(CustomUser, on_delete=models.PROTECT, related_name='created_feedback')
    
    def __str__(self):
        return f"{self.employee.username} - {self.feedback_type} on {self.date}"

    class Meta:
        ordering = ['-date']

