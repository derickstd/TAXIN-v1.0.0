from django.db import IntegrityError, models
from django.db.models.functions import Lower
from django.utils import timezone
from clients.models import Client
from core.models import User


def mark_overdue_handled_tasks(as_of=None):
    """Persist bad-debt labels for handled line items unpaid for over 12 months."""
    from django.utils import timezone
    items = JobCardLineItem.objects.filter(status='handled_not_paid').select_related('job_card')
    overdue_ids = [item.pk for item in items if item.is_bad_debt(as_of=as_of)]
    if overdue_ids:
        return JobCardLineItem.objects.filter(pk__in=overdue_ids).update(status='bad_debt')
    return 0

class ServiceType(models.Model):
    CATEGORY = [
        ('ura_filing','URA Filing'),('nssf','NSSF'),('ursb','URSB'),
        ('ura_advisory','URA Advisory'),('immigration','Immigration'),
        ('customs','Customs'),('advisory','Advisory'),('miscellaneous','Miscellaneous'),
        ('printing','Printing'),('stationery','Stationery'),
        ('lending','Lending'),('investment','Investment'),
    ]
    DEADLINE_TYPE = [
        ('monthly_15','15th of Following Month'),
        ('annual_dec31','Annual — 31 December'),
        ('annual_jun30','Annual — 30 June'),
        ('annual_ursb','URSB Annual (12 months from incorporation)'),
        ('none','No Fixed Deadline'),
    ]
    name = models.CharField(max_length=200)
    category = models.CharField(max_length=30)
    default_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    deadline_type = models.CharField(max_length=20, choices=DEADLINE_TYPE, default='none')
    is_recurring = models.BooleanField(default=False)
    vat_applicable = models.BooleanField(default=False)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    branches = models.ManyToManyField('core.Branch', blank=True, related_name='services')

    def __str__(self):
        return f"{self.name} (UGX {self.default_price:,.0f})"

    def get_category_display(self):
        return dict(self.CATEGORY).get(self.category, self.category)


class ServiceCategory(models.Model):
    name = models.CharField(max_length=30)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(Lower('name'), name='service_category_name_ci_unique'),
        ]

    def __str__(self):
        return self.name


class ClientServiceSubscription(models.Model):
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='subscriptions')
    service_type = models.ForeignKey(ServiceType, on_delete=models.CASCADE)
    negotiated_price = models.DecimalField(max_digits=12, decimal_places=2)
    is_active = models.BooleanField(default=True)
    start_date = models.DateField(auto_now_add=True)
    notes = models.CharField(max_length=300, blank=True)

    class Meta:
        unique_together = ('client', 'service_type')

    def __str__(self):
        return f"{self.client} — {self.service_type.name}"

class JobCard(models.Model):
    STATUS = [
        ('open','Open'),('in_progress','In Progress'),
        ('pending_payment','Pending Payment'),('completed','Completed'),('cancelled','Cancelled'),
    ]
    PRIORITY = [('normal','Normal'),('urgent','Urgent')]

    job_number = models.CharField(max_length=30, unique=True, editable=False)
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='job_cards')
    period_month = models.IntegerField(null=True, blank=True)
    period_year = models.IntegerField(null=True, blank=True)
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='assigned_jobs')
    status = models.CharField(max_length=20, choices=STATUS, default='open')
    priority = models.CharField(max_length=10, choices=PRIORITY, default='normal')
    notes = models.TextField(blank=True)
    due_date = models.DateField(null=True, blank=True)
    is_periodic = models.BooleanField(default=False)
    total_fee = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_jobs')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    branch = models.ForeignKey('core.Branch', null=True, blank=True, on_delete=models.SET_NULL, related_name='job_cards')

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if self.branch_id is None:
            from core.branch_access import get_taxman_branch

            company_ids = []
            if self.client_id:
                client = self.client
                if client.branch_id:
                    company_ids.append(client.branch.company_id)
                for user in (client.created_by, client.assigned_officer):
                    if user:
                        company_id = user.company_id
                        if not company_id and user.branch_id:
                            company_id = user.branch.company_id
                        if company_id:
                            company_ids.append(company_id)
            for user in (self.created_by, self.assigned_to):
                if user:
                    company_id = user.company_id
                    if not company_id and user.branch_id:
                        company_id = user.branch.company_id
                    if company_id:
                        company_ids.append(company_id)
            for company_id in company_ids:
                branch = get_taxman_branch(company_id)
                if branch:
                    self.branch = branch
                    if kwargs.get('update_fields') is not None:
                        kwargs['update_fields'] = set(kwargs['update_fields']) | {'branch'}
                    break
        if not self.job_number:
            from django.db.models import Max
            year = timezone.now().year
            for attempt in range(3):
                prefix = f'JC-{year}-'
                agg = JobCard.objects.filter(job_number__startswith=prefix).aggregate(m=Max('job_number'))
                last_num = 0
                if agg['m']:
                    try:
                        last_num = int(agg['m'].split('-')[-1])
                    except (ValueError, IndexError):
                        last_num = 0
                self.job_number = f'{prefix}{last_num + 1:04d}'
                try:
                    return super().save(*args, **kwargs)
                except IntegrityError:
                    if attempt == 2:
                        raise
            return
        super().save(*args, **kwargs)

    def get_period_label(self):
        if self.period_month and self.period_year:
            from calendar import month_name
            return f"{month_name[self.period_month]} {self.period_year}"
        return "—"

    def update_total(self):
        total = sum(li.negotiated_price + li.vat_amount for li in self.line_items.all())
        self.total_fee = total
        JobCard.objects.filter(pk=self.pk).update(total_fee=total)

    def __str__(self):
        return f"{self.job_number} — {self.client.get_display_name()}"

class JobCardLineItem(models.Model):
    ITEM_STATUS = [
        ('handled_paid','Handled & Paid'),
        ('handled_not_paid','Handled — Awaiting Payment'),
        ('bad_debt','Bad Debt — Over 12 Months'),
        ('paid_not_handled','Paid — Not Yet Handled'),
        ('not_handled','Not Yet Handled'),
    ]
    job_card = models.ForeignKey(JobCard, on_delete=models.CASCADE, related_name='line_items')
    service_type = models.ForeignKey(ServiceType, on_delete=models.SET_NULL, null=True)
    custom_description = models.CharField(max_length=300, blank=True)
    default_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    negotiated_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    vat_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    status = models.CharField(max_length=20, choices=ITEM_STATUS, default='not_handled')
    period_label = models.CharField(max_length=50, blank=True)
    notes = models.CharField(max_length=300, blank=True)

    def get_description(self):
        return self.custom_description or (self.service_type.name if self.service_type else 'Custom Service')

    def line_total(self):
        return self.negotiated_price + self.vat_amount

    def payment_due_date(self):
        """Return the date used to determine whether handled work is bad debt."""
        job = self.job_card
        if job.completed_at:
            return job.completed_at.date()
        if job.period_year and job.period_month:
            from datetime import date
            return date(job.period_year, job.period_month, 1)
        return job.created_at.date()

    def is_bad_debt(self, as_of=None):
        if self.status not in ('handled_not_paid', 'bad_debt'):
            return False
        from django.utils import timezone
        from datetime import timedelta
        return self.payment_due_date() <= (as_of or timezone.now().date()) - timedelta(days=365)

    def __str__(self):
        return f"{self.get_description()} — UGX {self.negotiated_price:,.0f}"

class StaffActivityLog(models.Model):
    job_card = models.ForeignKey(JobCard, on_delete=models.CASCADE, related_name='activity_logs')
    staff = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    action = models.CharField(max_length=300)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class TimeEntry(models.Model):
    job_card = models.ForeignKey(JobCard, on_delete=models.CASCADE, related_name='time_entries')
    staff = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    description = models.CharField(max_length=300)
    hours = models.DecimalField(max_digits=5, decimal_places=2)
    entry_date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-entry_date']

    def __str__(self):
        return f"{self.staff} — {self.hours}h on {self.job_card.job_number}"
