from decimal import Decimal

from django.db import models
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db.models import Q
from django.utils import timezone
from clients.models import Client
from services.models import JobCard
from core.models import User

class ExpenseCategory(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.CharField(max_length=300, blank=True)
    is_active = models.BooleanField(default=True)
    approval_required = models.BooleanField(default=True, help_text='Require approval for expenses in this category')
    def __str__(self): return self.name


class ExpenseApprovalSettings(models.Model):
    """
    Global settings for expense approval workflow.
    Admins can set thresholds and auto-approval rules.
    """
    auto_approve_under_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        help_text='Auto-approve expenses under this amount (0 = disabled)'
    )
    require_receipt_under_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=100000,
        help_text='Require receipt upload for expenses above this amount'
    )
    auto_approve_expense_categories = models.ManyToManyField(
        ExpenseCategory, blank=True, related_name='auto_approve_settings',
        help_text='Categories that are auto-approved regardless of amount'
    )
    
    class Meta:
        verbose_name_plural = 'Expense Approval Settings'
    
    def __str__(self):
        return 'Expense Approval Settings'


class EmployeeCompensation(models.Model):
    SALARY_MODE = [
        ('standard', 'Standard salary'),
        ('percentage', 'Percentage of branch accumulation'),
    ]
    PERCENTAGE_BASIS = [
        ('net_cash', 'Net accumulated cash'),
        ('total_inflow', 'Total branch inflows'),
        ('operating_profit', 'Operating profit'),
    ]

    employee = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name='compensation_config',
    )
    salary_mode = models.CharField(
        max_length=12, choices=SALARY_MODE, default='standard',
    )
    salary_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        validators=[MinValueValidator(0)],
    )
    salary_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    percentage_basis = models.CharField(
        max_length=20, choices=PERCENTAGE_BASIS, default='net_cash',
    )
    allowance_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        validators=[MinValueValidator(0)],
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['employee__first_name', 'employee__last_name', 'employee__username']

    def __str__(self):
        return f'Compensation settings for {self.employee}'


class EmployeeBranchPayTerms(models.Model):
    SALARY_MODE = EmployeeCompensation.SALARY_MODE
    PERCENTAGE_BASIS = EmployeeCompensation.PERCENTAGE_BASIS

    employee = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='branch_pay_terms',
    )
    branch = models.ForeignKey(
        'core.Branch', on_delete=models.CASCADE, related_name='employee_pay_terms',
    )
    salary_mode = models.CharField(
        max_length=12, choices=SALARY_MODE, default='standard',
    )
    salary_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        validators=[MinValueValidator(0)],
    )
    salary_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    percentage_basis = models.CharField(
        max_length=20, choices=PERCENTAGE_BASIS, default='net_cash',
    )
    allowance_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        validators=[MinValueValidator(0)],
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['employee__first_name', 'employee__last_name', 'branch__name']
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'branch'],
                name='unique_employee_branch_pay_terms',
            ),
        ]

    def __str__(self):
        return f'{self.employee} — {self.branch} pay terms'


class EmployeeServiceCommissionRate(models.Model):
    RATE_MODE = [
        ('percentage', 'Percentage of task fee'),
        ('fixed', 'Fixed amount per task'),
    ]

    employee = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='service_commission_rates',
    )
    branch = models.ForeignKey(
        'core.Branch', on_delete=models.CASCADE,
        related_name='employee_commission_rates',
    )
    service_type = models.ForeignKey(
        'services.ServiceType', on_delete=models.CASCADE,
        related_name='employee_commission_rates',
    )
    rate_mode = models.CharField(
        max_length=12, choices=RATE_MODE, default='percentage',
    )
    rate = models.DecimalField(
        max_digits=15, decimal_places=4, default=0,
        validators=[MinValueValidator(0)],
    )
    is_active = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['employee__first_name', 'branch__name', 'service_type__name']
        constraints = [
            models.UniqueConstraint(
                fields=['employee', 'branch', 'service_type'],
                name='unique_employee_branch_service_commission',
            ),
            models.CheckConstraint(
                condition=(
                    Q(rate_mode='fixed')
                    | Q(rate_mode='percentage', rate__lte=100)
                ),
                name='employee_service_commission_percentage_max_100',
            ),
        ]

    def __str__(self):
        return f'{self.employee} — {self.service_type} commission'


class Expense(models.Model):
    METHOD = [
        ('cash', 'Cash'),
        ('mobile_money', 'Mobile Money'),
        ('bank_transfer', 'Bank Transfer'),
        ('petty_cash', 'Petty Cash'),
        ('credit', 'Credit'),
    ]
    STATUS = [('draft','Draft'),('submitted','Submitted'),('approved','Approved'),('rejected','Rejected'),('reimbursed','Reimbursed')]
    COMPENSATION_TYPE = [
        ('salary', 'Salary'),
        ('allowance', 'Allowance'),
        ('commission', 'Commission'),
    ]
    expense_date = models.DateField()
    category = models.ForeignKey(
        ExpenseCategory, on_delete=models.SET_NULL, null=True, blank=True,
    )
    description = models.TextField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    supplier = models.CharField(max_length=200, blank=True)
    employee = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT,
        related_name='compensation_expenses',
    )
    compensation_type = models.CharField(
        max_length=10, choices=COMPENSATION_TYPE, blank=True, default='',
    )
    paid_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='paid_expenses',
    )
    payment_method = models.CharField(max_length=20, choices=METHOD, default='cash')
    reference = models.CharField(max_length=100, blank=True)
    receipt_upload = models.FileField(upload_to='receipts/', blank=True, null=True)
    client = models.ForeignKey(Client, on_delete=models.SET_NULL, null=True, blank=True)
    job_card = models.ForeignKey(JobCard, on_delete=models.SET_NULL, null=True, blank=True)
    is_billable = models.BooleanField(default=False)
    is_reimbursed = models.BooleanField(default=False)
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_expenses')
    status = models.CharField(max_length=20, choices=STATUS, default='draft')
    branch = models.ForeignKey(
        'core.Branch', null=True, blank=True, on_delete=models.SET_NULL, related_name='expenses',
    )
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_expenses')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(employee__isnull=True, compensation_type='')
                    | (
                        Q(
                            employee__isnull=False,
                            compensation_type__in=[
                                'salary', 'allowance', 'commission',
                            ],
                        ) & (
                            Q(
                                compensation_type='commission',
                                job_card__isnull=False,
                            )
                            | Q(
                                compensation_type__in=['salary', 'allowance'],
                            )
                        )
                    )
                ),
                name='expense_employee_compensation_type_consistent',
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(payment_method='credit') | Q(supplier__gt='')
                ),
                name='expense_credit_requires_supplier',
            ),
        ]

    def clean(self):
        if self.payment_method == 'credit' and not self.supplier.strip():
            raise ValidationError({
                'supplier': 'Enter the supplier for a credit expense.',
            })
        if self.employee_id and not self.compensation_type:
            raise ValidationError({
                'compensation_type': (
                    'Choose salary, allowance, or commission for this employee.'
                ),
            })
        if not self.employee_id and self.compensation_type:
            raise ValidationError({
                'employee': 'Select an employee for this compensation expense.',
            })
        if self.compensation_type == 'commission' and not self.job_card_id:
            raise ValidationError({
                'job_card': 'Select the job card for this commission payment.',
            })
        if (
            self.compensation_type == 'commission'
            and self.job_card_id
            and self.job_card.assigned_to_id != self.employee_id
        ):
            raise ValidationError({
                'job_card': 'The selected job card is not assigned to this employee.',
            })
        if (
            self.compensation_type == 'commission'
            and self.job_card_id
            and self.branch_id
            and self.job_card.branch_id
            and self.job_card.branch_id != self.branch_id
        ):
            raise ValidationError({
                'job_card': 'The selected job card belongs to a different branch.',
            })

    def save(self, *args, **kwargs):
        if self.branch_id is None:
            from core.branch_access import get_taxman_branch_for_record

            branch = get_taxman_branch_for_record(
                self.job_card,
                self.client,
                self.paid_by,
                self.created_by,
                self.employee,
            )
            if branch:
                self.branch = branch
                if kwargs.get('update_fields') is not None:
                    kwargs['update_fields'] = set(kwargs['update_fields']) | {'branch'}
        return super().save(*args, **kwargs)

    @property
    def display_category(self):
        if self.employee_id:
            return (
                f'{self.get_compensation_type_display()} — '
                f'{self.employee.get_full_name() or self.employee.username}'
            )
        return self.category.name if self.category_id else '—'

    def __str__(self):
        return f"{self.display_category} — UGX {self.amount:,.0f} on {self.expense_date}"


class ExpenseCreditPayment(models.Model):
    expense = models.ForeignKey(
        Expense, on_delete=models.PROTECT, related_name='credit_payments',
    )
    payment_date = models.DateField()
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    payment_method = models.CharField(
        max_length=20,
        choices=[method for method in Expense.METHOD if method[0] != 'credit'],
    )
    reference = models.CharField(max_length=100, blank=True)
    recorded_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='recorded_expense_credit_payments',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['payment_date', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0),
                name='expense_credit_payment_amount_positive',
            ),
        ]
        indexes = [
            models.Index(fields=['payment_date']),
        ]

    def clean(self):
        if self.expense_id and self.expense.payment_method != 'credit':
            raise ValidationError({
                'expense': 'Payments can only settle credit expenses.',
            })
        if self.payment_date and self.payment_date > timezone.localdate():
            raise ValidationError({
                'payment_date': 'A credit payment cannot be dated in the future.',
            })
        if (
            self.expense_id and self.payment_date
            and self.payment_date < self.expense.expense_date
        ):
            raise ValidationError({
                'payment_date': 'A credit payment cannot precede the expense date.',
            })

    def __str__(self):
        return (
            f'{self.expense.supplier} — UGX {self.amount:,.0f} '
            f'on {self.payment_date}'
        )
