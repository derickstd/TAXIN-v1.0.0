from decimal import Decimal
from django.db import models
from django.db import IntegrityError
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.utils import timezone
from clients.models import Client
from services.models import JobCard, ServiceType
from core.models import User

class Invoice(models.Model):
    DOC_TYPE = [
        ('invoice',   'Tax Invoice'),
        ('proforma',  'Pro Forma Invoice'),
        ('quotation', 'Quotation'),
    ]
    STATUS = [
        ('draft','Draft'),('sent','Sent'),('partially_paid','Partially Paid'),
        ('paid','Paid'),('overdue','Overdue'),('written_off','Written Off'),
    ]
    PAYMENT_METHOD = [
        ('cash','Cash'),('mobile_money','Mobile Money'),
        ('bank_transfer','Bank Transfer'),('mixed','Mixed'),
    ]

    invoice_number  = models.CharField(max_length=30, unique=True, editable=False)
    document_type   = models.CharField(max_length=20, choices=DOC_TYPE, default='invoice')
    client          = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='invoices')
    branch          = models.ForeignKey('core.Branch', null=True, blank=True, on_delete=models.SET_NULL, related_name='invoices')
    service_type    = models.ForeignKey(
        ServiceType, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='invoices',
    )
    is_credit_sale  = models.BooleanField(default=False)
    job_card        = models.OneToOneField(JobCard, on_delete=models.CASCADE,
                                           related_name='invoice', null=True, blank=True)
    date_issued     = models.DateField(auto_now_add=True)
    due_date        = models.DateField()
    valid_until     = models.DateField(null=True, blank=True)   # for quotations
    subtotal        = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    vat_total       = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    grand_total     = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    amount_paid     = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    status          = models.CharField(max_length=20, choices=STATUS, default='draft')
    payment_method  = models.CharField(max_length=20, choices=PAYMENT_METHOD, blank=True)
    notes           = models.TextField(blank=True)
    sent_via_whatsapp = models.BooleanField(default=False)
    sent_at         = models.DateTimeField(null=True, blank=True)
    created_by      = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    created_at      = models.DateTimeField(auto_now_add=True)
    updated_at      = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date_issued']

    @classmethod
    def number_prefix_for(cls, document_type):
        return {'invoice': 'INV', 'proforma': 'PRO', 'quotation': 'QUO'}.get(document_type, 'INV')

    @classmethod
    def next_invoice_number(cls, document_type, *, exclude_pk=None):
        year = timezone.now().year
        prefix = cls.number_prefix_for(document_type)
        qs = cls.objects.filter(invoice_number__startswith=f'{prefix}-{year}-')
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)

        max_num = 0
        for invoice_number in qs.values_list('invoice_number', flat=True):
            parts = (invoice_number or '').split('-')
            if len(parts) != 3 or parts[0] != prefix or parts[1] != str(year):
                continue
            try:
                max_num = max(max_num, int(parts[2]))
            except ValueError:
                continue
        return f'{prefix}-{year}-{max_num + 1:04d}'

    def save(self, *args, **kwargs):
        if self.branch_id is None:
            from core.branch_access import get_taxman_branch_for_record

            branch = get_taxman_branch_for_record(
                self.job_card,
                self.client,
                self.created_by,
            )
            if branch:
                self.branch = branch
                if kwargs.get('update_fields') is not None:
                    kwargs['update_fields'] = set(kwargs['update_fields']) | {'branch'}
        if not self.invoice_number:
            self.invoice_number = self.next_invoice_number(self.document_type, exclude_pk=self.pk)
        if not self.due_date:
            self.due_date = timezone.now().date() + timezone.timedelta(days=14)
        for _ in range(3):
            try:
                return super().save(*args, **kwargs)
            except IntegrityError as exc:
                if 'billing_invoice.invoice_number' not in str(exc) or self.pk:
                    raise
                self.invoice_number = self.next_invoice_number(self.document_type, exclude_pk=self.pk)
        return super().save(*args, **kwargs)

    @property
    def balance_due(self):
        return self.grand_total - self.amount_paid

    @property
    def balance(self):
        """Alias for balance_due for consistency"""
        return self.balance_due

    @property
    def days_overdue(self):
        if self.balance_due > 0 and timezone.now().date() > self.due_date:
            return (timezone.now().date() - self.due_date).days
        return 0

    @property
    def is_overdue(self):
        """Check if invoice is overdue"""
        return self.days_overdue > 0

    def aging_bucket(self):
        d = self.days_overdue
        if d == 0:   return 'Current'
        elif d <= 30: return '1–30 days'
        elif d <= 60: return '31–60 days'
        elif d <= 90: return '61–90 days'
        else:         return '90+ days'

    def update_status(self):
        """Recalculate and save invoice status only. amount_paid is managed by billing signals."""
        if self.amount_paid >= self.grand_total and self.grand_total > 0:
            self.status = 'paid'
        elif self.amount_paid > 0:
            self.status = 'partially_paid'
        elif self.status not in ('draft', 'written_off', 'paid') and timezone.now().date() > self.due_date:
            self.status = 'overdue'
        Invoice.objects.filter(pk=self.pk).update(status=self.status)

    def get_doc_label(self):
        return dict(self.DOC_TYPE).get(self.document_type, 'Invoice')

    def get_display_line_items(self):
        if not self.job_card:
            return []

        items = []
        for line in self.job_card.line_items.all():
            items.append({
                'description': line.get_description(),
                'period': line.period_label or '—',
                'list_rate': line.default_price or Decimal('0'),
                'your_price': line.negotiated_price or Decimal('0'),
                'total': (line.negotiated_price or Decimal('0')) + (line.vat_amount or Decimal('0')),
                'is_expense': False,
            })

        from expenses.models import Expense
        for expense in Expense.objects.filter(job_card=self.job_card, is_billable=True).order_by('expense_date', 'pk'):
            items.append({
                'description': f"Expense: {expense.description or expense.category.name if expense.category else 'Billable expense'}",
                'period': expense.expense_date.strftime('%b %Y'),
                'list_rate': Decimal('0'),
                'your_price': expense.amount or Decimal('0'),
                'total': expense.amount or Decimal('0'),
                'is_expense': True,
                'expense': expense,
            })

        return items

    def __str__(self):
        return f"{self.invoice_number} — {self.client.get_display_name()}"


class Payment(models.Model):
    METHOD = [('cash','Cash'),('mobile_money','Mobile Money'),('bank_transfer','Bank Transfer')]
    invoice       = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='payments', null=True, blank=True)
    client        = models.ForeignKey(Client, on_delete=models.SET_NULL, related_name='payments', null=True, blank=True)
    service_type  = models.ForeignKey(
        ServiceType, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='payments',
    )
    amount        = models.DecimalField(max_digits=15, decimal_places=2)
    payment_date  = models.DateField(default=timezone.now)
    method        = models.CharField(max_length=20, choices=METHOD, default='cash')
    reference     = models.CharField(max_length=100, blank=True)
    received_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    notes         = models.TextField(blank=True)
    created_at    = models.DateTimeField(auto_now_add=True)
    branch = models.ForeignKey('core.Branch', null=True, blank=True, on_delete=models.SET_NULL, related_name='payments')

    def save(self, *args, **kwargs):
        if self.invoice_id:
            self.client_id = self.invoice.client_id
        if self.branch_id is None:
            from core.branch_access import get_taxman_branch_for_record

            branch = get_taxman_branch_for_record(
                self.invoice,
                self.client,
                self.received_by,
            )
            if branch:
                self.branch = branch
                if kwargs.get('update_fields') is not None:
                    kwargs['update_fields'] = set(kwargs['update_fields']) | {'branch'}
        return super().save(*args, **kwargs)

    @property
    def receipt_number(self):
        """Generate receipt number from payment ID"""
        return f"RCT-{self.payment_date.year}-{self.pk:05d}"

    def get_payment_method_display(self):
        """Get human-readable payment method"""
        return dict(self.METHOD).get(self.method, self.method)

    def __str__(self):
        if self.invoice_id:
            return f"UGX {self.amount:,.0f} → {self.invoice.invoice_number}"
        customer = self.client.get_display_name() if self.client_id else 'Unassigned'
        return f"UGX {self.amount:,.0f} → {customer}"


class PaymentSubmission(models.Model):
    token = models.UUIDField(unique=True, editable=False)
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='payment_submissions',
    )
    action = models.CharField(max_length=32)
    message = models.TextField(blank=True)
    redirect_url = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class OtherIncome(models.Model):
    """
    Track external income/revenue sources outside the company invoicing system.
    Includes gifts, grants, interest, dividends, or other non-core revenue.
    """
    CATEGORY = [
        ('interest', 'Interest Income'),
        ('dividend', 'Dividend'),
        ('gift', 'Gift/Donation'),
        ('grant', 'Grant'),
        ('rental', 'Rental Income'),
        ('capital_injection', 'Capital Injection'),
        ('other', 'Other'),
    ]
    METHOD = [
        ('cash', 'Cash'),
        ('mobile_money', 'Mobile Money'),
        ('bank_transfer', 'Bank Transfer'),
    ]
    
    source_name = models.CharField(max_length=150, help_text='e.g., "SACCOS Interest", "Landlord Grant"')
    category = models.CharField(max_length=20, choices=CATEGORY, default='other')
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    income_date = models.DateField(help_text='Date income was received')
    collection_method = models.CharField(max_length=20, choices=METHOD, default='bank_transfer')
    reference = models.CharField(max_length=100, blank=True, help_text='e.g., transaction ID, check number')
    description = models.TextField(blank=True, help_text='Additional details about the income')
    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    branch = models.ForeignKey(
        'core.Branch', null=True, blank=True, on_delete=models.SET_NULL, related_name='other_income',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-income_date']
        indexes = [
            models.Index(fields=['-income_date']),
            models.Index(fields=['category']),
        ]

    def save(self, *args, **kwargs):
        if self.branch_id is None:
            from core.branch_access import get_taxman_branch_for_record

            branch = get_taxman_branch_for_record(self.recorded_by)
            if branch:
                self.branch = branch
                if kwargs.get('update_fields') is not None:
                    kwargs['update_fields'] = set(kwargs['update_fields']) | {'branch'}
        return super().save(*args, **kwargs)
    
    def __str__(self):
        return f"{self.source_name} — UGX {self.amount:,.0f} ({self.income_date})"


class BranchDailySummary(models.Model):
    branch = models.ForeignKey(
        'core.Branch', on_delete=models.CASCADE, related_name='daily_summaries',
    )
    business_date = models.DateField()
    opening_balance = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    cash_inflow = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    cash_outflow = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    closing_balance = models.DecimalField(max_digits=15, decimal_places=2)
    notes = models.TextField(blank=True)
    submitted_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name='branch_daily_summaries',
    )
    updated_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='updated_branch_daily_summaries',
    )
    reviewed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='reviewed_branch_daily_summaries',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-business_date', 'branch__name']
        constraints = [
            models.UniqueConstraint(
                fields=['branch', 'business_date'],
                name='unique_branch_daily_summary_date',
            ),
        ]

    @property
    def expected_closing_balance(self):
        return self.opening_balance + self.cash_inflow - self.cash_outflow

    @property
    def reconciliation_difference(self):
        return self.closing_balance - self.expected_closing_balance

    def __str__(self):
        return f'{self.branch.name} — {self.business_date}'


class BranchDailyTransaction(models.Model):
    DIRECTION = [
        ('inflow', 'Money in'),
        ('outflow', 'Money out'),
    ]
    CATEGORY = [
        ('service_receipt', 'Service / customer receipt'),
        ('retail_sale', 'Printing / stationery sale'),
        ('loan_principal_repayment', 'Loan principal repayment'),
        ('interest_income', 'Interest income'),
        ('other_income', 'Other income'),
        ('operating_expense', 'Operating expense'),
        ('drawing', 'Owner drawing'),
        ('capital_injection', 'Capital injection'),
        ('loan_disbursement', 'Loan disbursement'),
        ('transfer', 'Transfer'),
        ('other', 'Other'),
    ]
    ACCOUNT = [
        ('cash', 'Cash'),
        ('petty_cash', 'Petty cash'),
        ('mobile_money', 'Mobile money'),
        ('bank_transfer', 'Bank'),
        ('other', 'Other'),
    ]
    CATEGORY_DIRECTIONS = {
        'service_receipt': 'inflow',
        'retail_sale': 'inflow',
        'loan_principal_repayment': 'inflow',
        'interest_income': 'inflow',
        'other_income': 'inflow',
        'operating_expense': 'outflow',
        'drawing': 'outflow',
        'capital_injection': 'inflow',
        'loan_disbursement': 'outflow',
    }
    COMPENSATION_TYPE = [
        ('salary', 'Salary'),
        ('allowance', 'Allowance'),
        ('commission', 'Commission'),
    ]

    branch = models.ForeignKey(
        'core.Branch', on_delete=models.PROTECT, related_name='daily_transactions',
    )
    expense_category = models.ForeignKey(
        'expenses.ExpenseCategory',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='branch_daily_transactions',
    )
    employee = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT,
        related_name='employee_daily_payments',
    )
    job_card = models.ForeignKey(
        JobCard, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='employee_commission_transactions',
    )
    compensation_type = models.CharField(
        max_length=10, choices=COMPENSATION_TYPE, blank=True, default='',
    )
    business_date = models.DateField()
    direction = models.CharField(max_length=10, choices=DIRECTION)
    category = models.CharField(max_length=32, choices=CATEGORY)
    description = models.CharField(max_length=255)
    account = models.CharField(max_length=20, choices=ACCOUNT, default='cash')
    amount = models.DecimalField(
        max_digits=15, decimal_places=2, validators=[MinValueValidator(Decimal('0.01'))],
    )
    reference = models.CharField(max_length=100, blank=True)
    entered_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT,
        related_name='branch_daily_transactions',
    )
    source_expense = models.OneToOneField(
        'expenses.Expense',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='branch_daily_entry',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-business_date', '-created_at']
        indexes = [
            models.Index(fields=['branch', 'business_date']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(employee__isnull=True, compensation_type='')
                    | models.Q(
                        employee__isnull=False,
                        compensation_type__in=[
                            'salary', 'allowance', 'commission',
                        ],
                        direction='outflow',
                        category='operating_expense',
                        expense_category__isnull=True,
                    ) & (
                        models.Q(
                            compensation_type='commission',
                            job_card__isnull=False,
                        )
                        | models.Q(
                            compensation_type__in=['salary', 'allowance'],
                        )
                    )
                ),
                name='daily_transaction_employee_compensation_consistent',
            ),
            models.UniqueConstraint(
                fields=['branch', 'business_date', 'reference'],
                condition=~models.Q(reference=''),
                name='unique_branch_daily_transaction_reference',
            ),
        ]

    def clean(self):
        errors = {}
        if self.employee_id and (
            self.direction != 'outflow'
            or self.category != 'operating_expense'
            or self.expense_category_id
        ):
            errors['employee'] = (
                'Employee pay must be recorded as an operating expense.'
            )
        if self.employee_id and not self.compensation_type:
            errors['compensation_type'] = (
                'Choose salary, allowance, or commission for this employee.'
            )
        if not self.employee_id and self.compensation_type:
            errors['employee'] = 'Select an employee for this compensation payment.'
        if self.compensation_type == 'commission' and not self.job_card_id:
            errors['job_card'] = (
                'Select the job card for this commission payment.'
            )
        if (
            self.compensation_type == 'commission'
            and self.job_card_id
            and self.job_card.assigned_to_id != self.employee_id
        ):
            errors['job_card'] = (
                'The selected job card is not assigned to this employee.'
            )
        if (
            self.compensation_type == 'commission'
            and self.job_card_id
            and self.branch_id
            and self.job_card.branch_id
            and self.job_card.branch_id != self.branch_id
        ):
            errors['job_card'] = (
                'The selected job card belongs to a different branch.'
            )
        if self.branch_id and not self.branch.external_reporting:
            errors['branch'] = 'Manual ledger entries are only for externally managed branches.'
        if self.expense_category_id and (
            self.direction != 'outflow' or self.category != 'operating_expense'
        ):
            errors['expense_category'] = (
                'An expense category can only be used for operating expenses.'
            )
        expected_direction = self.CATEGORY_DIRECTIONS.get(self.category)
        if expected_direction and self.direction != expected_direction:
            errors['direction'] = 'The selected category does not match the transaction direction.'
        if self.business_date and self.business_date > timezone.localdate():
            errors['business_date'] = 'A transaction cannot be dated in the future.'
        if errors:
            raise ValidationError(errors)

    @property
    def display_category(self):
        if self.employee_id:
            return (
                f'{self.get_compensation_type_display()} — '
                f'{self.employee.get_full_name() or self.employee.username}'
            )
        if self.expense_category_id:
            return self.expense_category.name
        return self.get_category_display()

    def __str__(self):
        return f'{self.branch.name} — {self.business_date} — {self.display_category}'
