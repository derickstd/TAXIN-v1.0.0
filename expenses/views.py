from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse
from django.core.paginator import Paginator
from django.urls import reverse
from django.db import IntegrityError, transaction
from django.db.models import DecimalField, F, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.views.decorators.http import require_GET
from decimal import Decimal
from .models import (
    EmployeeBranchPayTerms, EmployeeCompensation, Expense,
    ExpenseCategory, ExpenseCreditPayment,
)
from django import forms
from clients.models import Client
from services.models import JobCard
from billing.models import BranchDailySummary, BranchDailyTransaction
from core.models import Branch, User
from core.decorators import manager_or_admin_required, role_required
import datetime
from core.utils import paginate_queryset
from core.branch_access import accessible_branches, get_entry_branch, scope_queryset
from .payroll import (
    employee_pay_estimates, employee_payable_amount,
    payroll_employee_queryset,
)


class OptionalModelChoiceField(forms.ModelChoiceField):
    """ModelChoiceField that safely handles empty string values."""
    def to_python(self, value):
        if value == '' or value is None:
            return None
        return super().to_python(value)


class ExpenseCategorySelectionField(forms.ChoiceField):
    def valid_value(self, value):
        return super().valid_value(value) or str(value).isdigit()


class ExpenseForm(forms.ModelForm):
    category = ExpenseCategorySelectionField(
        choices=[('', 'Select a category or employee...')],
    )
    employee = OptionalModelChoiceField(
        queryset=User.objects.none(),
        required=False,
        widget=forms.HiddenInput,
    )
    compensation_type = forms.ChoiceField(
        choices=[('', 'Select salary, allowance, or commission...')]
        + Expense.COMPENSATION_TYPE,
        required=False,
        widget=forms.RadioSelect,
    )

    client = OptionalModelChoiceField(
        queryset=Client.objects.order_by('full_name'),
        required=False,
        empty_label='— None —'
    )
    job_card = OptionalModelChoiceField(
        queryset=JobCard.objects.order_by('-created_at'),
        required=False,
        empty_label='— None —'
    )

    class Meta:
        model = Expense
        fields = ['expense_date', 'category', 'description', 'amount',
                  'supplier',
                  'employee', 'compensation_type',
                  'payment_method', 'reference', 'receipt_upload',
                  'client', 'job_card', 'is_billable']
        widgets = {'expense_date': forms.DateInput(attrs={'type': 'date'}),
                   'description': forms.Textarea(attrs={'rows': 2})}

    def __init__(
        self, *args, user=None, branch=None, **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.fields['expense_date'].initial = datetime.date.today()
        self.expense_categories = ExpenseCategory.objects.filter(
            is_active=True,
        ).order_by('name')
        categories = list(self.expense_categories)
        self.fields['client'].queryset = scope_queryset(
            user, Client.objects.order_by('full_name'),
        ) if user else Client.objects.order_by('full_name')
        self.fields['job_card'].queryset = scope_queryset(
            user, JobCard.objects.order_by('-created_at'),
        ) if user else JobCard.objects.order_by('-created_at')
        self.fields['job_card'].widget.attrs.update({
            'class': 'form-control s2',
            'data-ph': 'Search job cards...',
        })
        self.fields['supplier'].widget.attrs.update({
            'class': 'form-control',
            'list': 'creditSupplierOptions',
            'autocomplete': 'off',
        })
        employees = payroll_employee_queryset(user, branch=branch).select_related(
            'compensation_config',
        ).order_by('first_name', 'last_name', 'username') if user else User.objects.none()
        self.fields['employee'].queryset = employees
        self.employee_options = list(employees)
        self.fields['category'].choices = [
            ('', 'Select a category or employee...'),
            ('Expense categories', [
                (f'category:{category.pk}', category.name)
                for category in categories
            ]),
            ('Employees', [
                (
                    f'employee:{employee.pk}',
                    employee.get_full_name() or employee.username,
                )
                for employee in self.employee_options
            ]),
        ]
        self.fields['category'].widget.attrs.update({
            'class': 'form-ctrl s2',
            'data-ph': 'Search categories or employees...',
        })
        self.payroll_branch = branch
        if self.instance.pk:
            if self.instance.employee_id:
                self.initial['category'] = f'employee:{self.instance.employee_id}'
            elif self.instance.category_id:
                self.initial['category'] = f'category:{self.instance.category_id}'
        for f in ['reference', 'receipt_upload', 'is_billable']:
            self.fields[f].required = False

    def clean_category(self):
        selected = self.cleaned_data['category']
        kind, separator, identifier = selected.partition(':')
        if not separator:
            kind, identifier = 'category', selected
        try:
            pk = int(identifier)
        except ValueError as exc:
            raise forms.ValidationError('Select a valid category or employee.') from exc

        self.selected_employee = None
        if kind == 'employee':
            try:
                self.selected_employee = self.fields['employee'].queryset.get(pk=pk)
            except User.DoesNotExist as exc:
                raise forms.ValidationError('Select an available employee.') from exc
            return None
        if kind == 'category':
            try:
                return self.expense_categories.get(pk=pk)
            except ExpenseCategory.DoesNotExist as exc:
                raise forms.ValidationError('Select an active expense category.') from exc
        raise forms.ValidationError('Select a valid category or employee.')

    def clean_supplier(self):
        return ' '.join(self.cleaned_data.get('supplier', '').split())

    def clean(self):
        cleaned_data = super().clean()
        if (
            cleaned_data.get('payment_method') == 'credit'
            and not cleaned_data.get('supplier')
        ):
            self.add_error('supplier', 'Enter the supplier for a credit expense.')
        employee = (
            getattr(self, 'selected_employee', None)
            or cleaned_data.get('employee')
        )
        if employee and not getattr(self, 'selected_employee', None):
            cleaned_data['category'] = None
        cleaned_data['employee'] = employee
        compensation_type = cleaned_data.get('compensation_type')
        if employee and not compensation_type:
            self.add_error(
                'compensation_type',
                'Choose whether this employee expense is salary, allowance, or commission.',
            )
        elif compensation_type and not employee:
            self.add_error(
                'employee',
                'Select an employee for this compensation expense.',
            )
        try:
            compensation = (
                EmployeeBranchPayTerms.objects.filter(
                    employee=employee, branch=self.payroll_branch,
                ).first()
                if employee and self.payroll_branch else None
            )
            if employee and compensation is None:
                compensation = employee.compensation_config
        except EmployeeCompensation.DoesNotExist:
            compensation = None
        if (
            employee and compensation_type == 'salary' and compensation
            and compensation.salary_mode == 'percentage'
            and not self.payroll_branch
        ):
            self.add_error(
                'category',
                'A branch is required to calculate percentage-based salary.',
            )
        if employee and compensation_type == 'commission':
            job_card = cleaned_data.get('job_card')
            if not job_card:
                if 'job_card' not in self.errors:
                    self.add_error(
                        'job_card',
                        'Select the job card for this commission payment.',
                    )
            elif job_card.assigned_to_id != employee.pk:
                self.add_error(
                    'job_card',
                    'The selected job card is not assigned to this employee.',
                )
            elif (
                self.payroll_branch and job_card.branch_id
                and job_card.branch_id != self.payroll_branch.pk
            ):
                self.add_error(
                    'job_card',
                    'The selected job card belongs to a different branch.',
                )
            else:
                try:
                    commission_due = employee_payable_amount(
                        employee,
                        self.payroll_branch,
                        cleaned_data.get('expense_date'),
                        'commission',
                        job_card=job_card,
                        exclude_expense_id=self.instance.pk,
                    )
                except ValueError as exc:
                    self.add_error('job_card', str(exc))
                else:
                    amount = cleaned_data.get('amount')
                    if commission_due <= 0:
                        self.add_error(
                            'job_card',
                            'No unpaid commission is currently due for this job card.',
                        )
                    elif amount is not None and amount > commission_due:
                        self.add_error(
                            'amount',
                            'Commission payment exceeds the unpaid amount for this job card.',
                        )
        return cleaned_data


class ExpenseCreditPaymentForm(forms.ModelForm):
    class Meta:
        model = ExpenseCreditPayment
        fields = ['payment_date', 'amount', 'payment_method', 'reference']
        widgets = {
            'payment_date': forms.DateInput(attrs={'type': 'date'}),
            'amount': forms.NumberInput(attrs={
                'min': '0.01', 'step': '0.01',
            }),
            'reference': forms.TextInput(attrs={
                'maxlength': '100',
                'placeholder': 'Receipt or payment reference (optional)',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['payment_date'].initial = timezone.localdate()
        self.fields['amount'].min_value = Decimal('0.01')
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'
        self.fields['payment_method'].widget.attrs['class'] = 'form-control'

    def clean_payment_date(self):
        payment_date = self.cleaned_data['payment_date']
        if payment_date > timezone.localdate():
            raise forms.ValidationError(
                'A credit payment cannot be dated in the future.',
            )
        return payment_date


@login_required
def expense_list(request):
    decimal_amount = DecimalField(max_digits=12, decimal_places=2)
    all_expenses = scope_queryset(
        request.user, Expense.objects.select_related('category', 'paid_by'),
    )
    expenses = all_expenses.order_by('-expense_date')
    cat = request.GET.get('category', '')
    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()

    if cat:
        expenses = expenses.filter(category_id=cat)

    start_date = None
    end_date = None
    if start_date_str:
        try:
            start_date = datetime.date.fromisoformat(start_date_str)
            expenses = expenses.filter(expense_date__gte=start_date)
        except ValueError:
            start_date = None
    if end_date_str:
        try:
            end_date = datetime.date.fromisoformat(end_date_str)
            expenses = expenses.filter(expense_date__lte=end_date)
        except ValueError:
            end_date = None

    total = expenses.aggregate(s=Sum('amount'))['s'] or 0
    approved_total = expenses.filter(status='approved').aggregate(s=Sum('amount'))['s'] or 0
    pending_count = expenses.filter(status='submitted').count()
    by_cat = expenses.values('category__name').annotate(total=Sum('amount')).order_by('-total')
    expenses = expenses.annotate(
        settled_amount=Coalesce(
            Sum('credit_payments__amount'),
            Value(Decimal('0')),
            output_field=decimal_amount,
        ),
    ).annotate(
        credit_balance=F('amount') - F('settled_amount'),
    )
    credit_expenses = all_expenses.filter(
        payment_method='credit', status__in=('submitted', 'approved'),
    ).select_related('category').annotate(
        settled_amount=Coalesce(
            Sum('credit_payments__amount'),
            Value(Decimal('0')),
            output_field=decimal_amount,
        ),
    )
    credit_balances = {}
    for expense in credit_expenses:
        outstanding = expense.amount - expense.settled_amount
        if outstanding <= 0:
            continue
        category_name = expense.category.name if expense.category_id else 'Other'
        key = (expense.supplier.casefold(), category_name)
        row = credit_balances.setdefault(
            key,
            {
                'supplier': expense.supplier,
                'category': category_name,
                'balance': Decimal('0'),
            },
        )
        row['balance'] += outstanding
    credit_balances = sorted(
        credit_balances.values(),
        key=lambda item: (item['supplier'].casefold(), item['category'].casefold()),
    )
    credit_balance_total = sum(
        (item['balance'] for item in credit_balances), Decimal('0'),
    )
    categories = ExpenseCategory.objects.filter(is_active=True).order_by('name')
    page_obj = paginate_queryset(request, expenses, per_page=25)
    return render(request, 'expenses/expense_list.html', {
        'expenses': page_obj, 'page_obj': page_obj, 'total': total, 'approved_total': approved_total,
        'pending_count': pending_count, 'by_cat': by_cat,
        'categories': categories, 'cat_filter': cat,
        'start_date': start_date_str, 'end_date': end_date_str,
        'credit_balances': credit_balances,
        'credit_balance_total': credit_balance_total,
    })


@login_required
@role_required(['manager', 'admin', 'ceo'])
def salary_report(request):
    report_branch = get_entry_branch(request.user)
    employees = payroll_employee_queryset(
        request.user, branch=report_branch,
    ).order_by(
        'first_name', 'last_name', 'username',
    )
    expenses = scope_queryset(
        request.user,
        Expense.objects.filter(employee__isnull=False).select_related(
            'employee', 'category', 'branch',
        ).filter(branch_daily_entry__isnull=True),
    ).order_by('-expense_date', '-pk')
    ledger_entries = scope_queryset(
        request.user,
        BranchDailyTransaction.objects.filter(
            employee__isnull=False,
        ).select_related('employee', 'branch'),
    )

    employee_id = request.GET.get('employee', '').strip()
    employee_filter = ''
    if employee_id:
        try:
            employee_id = int(employee_id)
            valid_employee = employees.filter(pk=employee_id).exists()
        except (TypeError, ValueError):
            valid_employee = False
        if valid_employee:
            employee_filter = str(employee_id)
            expenses = expenses.filter(employee_id=employee_id)
            ledger_entries = ledger_entries.filter(employee_id=employee_id)
        else:
            employee_id = ''

    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()
    today = timezone.localdate()
    if not start_date_str:
        start_date_str = today.replace(day=1).isoformat()
    if not end_date_str:
        end_date_str = today.isoformat()
    if start_date_str:
        try:
            start_date = datetime.date.fromisoformat(start_date_str)
            expenses = expenses.filter(expense_date__gte=start_date)
            ledger_entries = ledger_entries.filter(business_date__gte=start_date)
        except ValueError:
            start_date_str = ''
    if end_date_str:
        try:
            end_date = datetime.date.fromisoformat(end_date_str)
            expenses = expenses.filter(expense_date__lte=end_date)
            ledger_entries = ledger_entries.filter(business_date__lte=end_date)
        except ValueError:
            end_date_str = ''

    estimate_employees = (
        employees.filter(pk=employee_filter) if employee_filter else employees
    )
    pay_estimates = employee_pay_estimates(
        request.user, estimate_employees, today,
    )
    records = [
        {
            'date': expense.expense_date,
            'employee': expense.employee,
            'compensation_type': expense.get_compensation_type_display(),
            'category': (
                expense.category.name if expense.category_id
                else f'{expense.get_compensation_type_display()} expense'
            ),
            'description': expense.description,
            'amount': expense.amount,
            'status': expense.get_status_display(),
            'branch': expense.branch,
        }
        for expense in expenses
    ]
    records.extend(
        {
            'date': entry.business_date,
            'employee': entry.employee,
            'compensation_type': entry.get_compensation_type_display(),
            'category': entry.display_category,
            'description': entry.description,
            'amount': entry.amount,
            'status': 'Branch ledger',
            'branch': entry.branch,
        }
        for entry in ledger_entries
    )
    records.sort(key=lambda item: (item['date'], item['employee'].username), reverse=True)
    salary_total = sum(
        (item['amount'] for item in records if item['compensation_type'] == 'Salary'),
        Decimal('0'),
    )
    allowance_total = sum(
        (item['amount'] for item in records if item['compensation_type'] == 'Allowance'),
        Decimal('0'),
    )
    commission_total = sum(
        (item['amount'] for item in records if item['compensation_type'] == 'Commission'),
        Decimal('0'),
    )
    total = salary_total + allowance_total + commission_total
    page_obj = Paginator(records, 25).get_page(request.GET.get('page'))
    return render(request, 'expenses/salary_report.html', {
        'expenses': page_obj,
        'page_obj': page_obj,
        'employees': employees,
        'employee_filter': employee_filter,
        'start_date': start_date_str,
        'end_date': end_date_str,
        'pay_estimates': pay_estimates,
        'estimate_month': today.strftime('%B %Y'),
        'salary_total': salary_total,
        'allowance_total': allowance_total,
        'commission_total': commission_total,
        'total': total,
    })


@login_required
def vendor_report(request):
    zero = Decimal('0')
    decimal_amount = DecimalField(max_digits=15, decimal_places=2)
    credit_expenses = scope_queryset(
        request.user,
        Expense.objects.filter(
            payment_method='credit',
            status__in=('submitted', 'approved'),
        ).exclude(supplier=''),
    )
    vendor_names = {}
    for supplier in credit_expenses.order_by().values_list(
        'supplier', flat=True,
    ).distinct():
        vendor_names.setdefault(supplier.casefold(), supplier)
    vendor_options = sorted(vendor_names.values(), key=str.casefold)

    requested_vendor = request.GET.get('vendor', '').strip()
    selected_vendor = vendor_names.get(requested_vendor.casefold(), '')
    if requested_vendor and not selected_vendor:
        messages.error(request, 'Select a vendor from the available list.')

    start_date_str = request.GET.get('start_date', '').strip()
    end_date_str = request.GET.get('end_date', '').strip()
    try:
        start_date = (
            datetime.date.fromisoformat(start_date_str)
            if start_date_str else None
        )
    except ValueError:
        start_date = None
        start_date_str = ''
        messages.error(request, 'Enter a valid start date.')
    try:
        end_date = (
            datetime.date.fromisoformat(end_date_str)
            if end_date_str else None
        )
    except ValueError:
        end_date = None
        end_date_str = ''
        messages.error(request, 'Enter a valid end date.')
    if start_date and end_date and start_date > end_date:
        start_date = end_date = None
        start_date_str = end_date_str = ''
        messages.error(request, 'The start date must be on or before the end date.')

    summaries_by_vendor = {}
    summary_expenses = credit_expenses.annotate(
        paid_total=Coalesce(
            Sum('credit_payments__amount'),
            Value(zero),
            output_field=decimal_amount,
        ),
    ).select_related('branch')
    for expense in summary_expenses:
        key = expense.supplier.casefold()
        summary = summaries_by_vendor.setdefault(
            key,
            {
                'supplier': vendor_names[key],
                'credit_total': zero,
                'paid_total': zero,
                'outstanding': zero,
                'expense_count': 0,
            },
        )
        summary['credit_total'] += expense.amount
        summary['paid_total'] += expense.paid_total
        summary['outstanding'] += max(
            expense.amount - expense.paid_total, zero,
        )
        summary['expense_count'] += 1
    vendor_summaries = sorted(
        summaries_by_vendor.values(),
        key=lambda item: item['supplier'].casefold(),
    )
    total_credit = sum(
        (item['credit_total'] for item in vendor_summaries), zero,
    )
    total_paid = sum(
        (item['paid_total'] for item in vendor_summaries), zero,
    )
    total_outstanding = sum(
        (item['outstanding'] for item in vendor_summaries), zero,
    )
    selected_summary = next(
        (
            item for item in vendor_summaries
            if item['supplier'].casefold() == selected_vendor.casefold()
        ),
        None,
    )

    transaction_page = None
    opening_balance = zero
    closing_balance = zero
    if selected_vendor:
        selected_expenses = credit_expenses.filter(
            supplier__iexact=selected_vendor,
        )
        payments = ExpenseCreditPayment.objects.filter(
            expense__in=selected_expenses,
        ).select_related('expense__branch', 'recorded_by')
        if start_date:
            prior_credit = selected_expenses.filter(
                expense_date__lt=start_date,
            ).aggregate(total=Sum('amount'))['total'] or zero
            prior_payments = payments.filter(
                payment_date__lt=start_date,
            ).aggregate(total=Sum('amount'))['total'] or zero
            opening_balance = prior_credit - prior_payments

        statement_expenses = selected_expenses
        statement_payments = payments
        if start_date:
            statement_expenses = statement_expenses.filter(
                expense_date__gte=start_date,
            )
            statement_payments = statement_payments.filter(
                payment_date__gte=start_date,
            )
        if end_date:
            statement_expenses = statement_expenses.filter(
                expense_date__lte=end_date,
            )
            statement_payments = statement_payments.filter(
                payment_date__lte=end_date,
            )

        transactions = []
        for expense in statement_expenses.select_related(
            'branch', 'category', 'created_by',
        ):
            transactions.append({
                'date': expense.expense_date,
                'sort_order': 0,
                'id': expense.pk,
                'type': 'Credit expense',
                'category': expense.display_category,
                'description': expense.description,
                'branch': expense.branch,
                'reference': expense.reference or '—',
                'method': 'Credit',
                'charged': expense.amount,
                'paid': zero,
                'status': expense.get_status_display(),
                'recorded_by': (
                    expense.created_by.get_full_name()
                    or expense.created_by.username
                    if expense.created_by_id else '—'
                ),
            })
        for payment in statement_payments:
            expense = payment.expense
            transactions.append({
                'date': payment.payment_date,
                'sort_order': 1,
                'id': payment.pk,
                'type': 'Supplier payment',
                'category': expense.display_category,
                'description': expense.description,
                'branch': expense.branch,
                'reference': payment.reference or '—',
                'method': payment.get_payment_method_display(),
                'charged': zero,
                'paid': payment.amount,
                'status': 'Paid',
                'recorded_by': (
                    payment.recorded_by.get_full_name()
                    or payment.recorded_by.username
                    if payment.recorded_by_id else '—'
                ),
            })
        transactions.sort(
            key=lambda item: (item['date'], item['sort_order'], item['id']),
        )
        running_balance = opening_balance
        for item in transactions:
            running_balance += item['charged'] - item['paid']
            item['balance'] = running_balance
        closing_balance = running_balance
        transaction_page = Paginator(transactions, 50).get_page(
            request.GET.get('page'),
        )

    return render(request, 'expenses/vendor_report.html', {
        'vendor_options': vendor_options,
        'vendor_summaries': vendor_summaries,
        'selected_vendor': selected_vendor,
        'selected_summary': selected_summary,
        'start_date': start_date,
        'end_date': end_date,
        'start_date_str': start_date_str,
        'end_date_str': end_date_str,
        'total_credit': total_credit,
        'total_paid': total_paid,
        'total_outstanding': total_outstanding,
        'transactions': transaction_page,
        'page_obj': transaction_page,
        'opening_balance': opening_balance,
        'closing_balance': closing_balance,
    })


@login_required
def expense_create(request):
    branch = get_entry_branch(request.user)
    if branch and branch.external_reporting:
        messages.info(request, 'Record external-branch expense totals in Branch Daily Entries.')
        ledger_url = reverse('documents:branch_daily_expense')
        return redirect(
            f'{ledger_url}?branch={branch.pk}&open=transaction'
            '&direction=outflow&category=operating_expense'
        )
    if request.method == 'POST':
        form = ExpenseForm(
            request.POST, request.FILES, user=request.user,
            branch=branch,
        )
        if form.is_valid():
            exp = form.save(commit=False)
            exp.paid_by = (
                None if exp.payment_method == 'credit' else request.user
            )
            exp.created_by = request.user
            exp.status = 'submitted'
            exp.branch = branch
            exp.save()
            messages.success(request, 'Expense logged and submitted for approval.')
            return redirect('expenses:list')
        messages.error(request, 'Please fix the errors below.')
    else:
        form = ExpenseForm(
            user=request.user, branch=branch,
        )
    return render(request, 'expenses/expense_form.html', {
        'form': form,
        'today': datetime.date.today().isoformat(),
        'branch': branch,
        'supplier_names': (
            scope_queryset(
                request.user,
                Expense.objects.filter(payment_method='credit'),
            ).exclude(supplier='').values_list(
                'supplier', flat=True,
            ).distinct().order_by('supplier')
        ),
    })


@manager_or_admin_required
def credit_settle(request, pk):
    expense_queryset = scope_queryset(
        request.user,
        Expense.objects.filter(payment_method='credit'),
    )
    if request.method == 'POST':
        form = ExpenseCreditPaymentForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    expense = get_object_or_404(
                        expense_queryset.select_for_update(of=('self',)), pk=pk,
                    )
                    if expense.status != 'approved':
                        form.add_error(
                            None,
                            'Approve this credit expense before recording payment.',
                        )
                    else:
                        paid = expense.credit_payments.aggregate(
                            total=Sum('amount'),
                        )['total'] or Decimal('0')
                        remaining = expense.amount - paid
                        amount = form.cleaned_data['amount']
                        locked_summary = None
                        if (
                            expense.branch_id
                            and expense.branch.external_reporting
                        ):
                            locked_summary = BranchDailySummary.objects.select_for_update().filter(
                                branch=expense.branch,
                                business_date=form.cleaned_data['payment_date'],
                            ).first()
                        if remaining <= 0:
                            form.add_error(
                                None,
                                'This credit expense has already been fully paid.',
                            )
                        elif form.cleaned_data['payment_date'] < expense.expense_date:
                            form.add_error(
                                'payment_date',
                                'A credit payment cannot precede the expense date.',
                            )
                        elif amount > remaining:
                            form.add_error(
                                'amount',
                                f'Payment cannot exceed the remaining balance '
                                f'of UGX {remaining:,.2f}.',
                            )
                        elif (
                            locked_summary and locked_summary.reviewed_at
                        ):
                            form.add_error(
                                'payment_date',
                                'This branch day has been reviewed and locked.',
                            )
                        else:
                            payment = form.save(commit=False)
                            payment.expense = expense
                            payment.recorded_by = request.user
                            payment.full_clean()
                            payment.save()
                            if expense.branch_id and expense.branch.external_reporting:
                                account_by_method = {
                                    'cash': 'cash',
                                    'petty_cash': 'petty_cash',
                                    'mobile_money': 'mobile_money',
                                    'bank_transfer': 'bank_transfer',
                                }
                                BranchDailyTransaction.objects.create(
                                    branch=expense.branch,
                                    business_date=payment.payment_date,
                                    direction='outflow',
                                    category='operating_expense',
                                    expense_category=(
                                        None if expense.employee_id
                                        else expense.category
                                    ),
                                    description=(
                                        f'Credit payment to {expense.supplier}: '
                                        f'{expense.description}'
                                    )[:255],
                                    account=account_by_method[
                                        payment.payment_method
                                    ],
                                    amount=payment.amount,
                                    reference=payment.reference,
                                    entered_by=request.user,
                                )
                if not form.errors:
                    messages.success(request, 'Credit payment recorded.')
                    return redirect('expenses:list')
            except IntegrityError:
                form.add_error(
                    'reference',
                    'That reference already exists in the branch ledger for this date.',
                )
    else:
        expense = get_object_or_404(expense_queryset, pk=pk)
        if expense.status != 'approved':
            messages.error(
                request, 'Approve this credit expense before recording payment.',
            )
            return redirect('expenses:list')
        paid = expense.credit_payments.aggregate(
            total=Sum('amount'),
        )['total'] or Decimal('0')
        form = ExpenseCreditPaymentForm(initial={
            'amount': max(expense.amount - paid, Decimal('0')),
        })
    expense = get_object_or_404(expense_queryset, pk=pk)
    paid = expense.credit_payments.aggregate(
        total=Sum('amount'),
    )['total'] or Decimal('0')
    return render(request, 'expenses/credit_settlement_form.html', {
        'form': form,
        'expense': expense,
        'remaining': max(expense.amount - paid, Decimal('0')),
    })


@login_required
@require_GET
def employee_payable(request):
    employee_id = request.GET.get('employee', '')
    compensation_type = request.GET.get('type', '')
    raw_date = request.GET.get('date', '')
    try:
        business_date = (
            datetime.date.fromisoformat(raw_date)
            if raw_date else timezone.localdate()
        )
    except ValueError:
        return JsonResponse({'error': 'Enter a valid business date.'}, status=400)
    if business_date > timezone.localdate():
        return JsonResponse(
            {'error': 'A transaction cannot be dated in the future.'},
            status=400,
        )

    branch_id = request.GET.get('branch', '')
    if branch_id:
        try:
            branch = accessible_branches(request.user).get(pk=int(branch_id))
        except (TypeError, ValueError, Branch.DoesNotExist):
            return JsonResponse({'error': 'Select an accessible branch.'}, status=400)
    else:
        branch = get_entry_branch(request.user)

    try:
        employee_id = int(employee_id)
        employee = payroll_employee_queryset(
            request.user, branch=branch,
        ).get(pk=employee_id)
    except (TypeError, ValueError, User.DoesNotExist):
        return JsonResponse({'error': 'Select an available employee.'}, status=400)

    job_card = None
    job_card_id = request.GET.get('job_card', '')
    if job_card_id:
        try:
            job_card = scope_queryset(
                request.user, JobCard.objects.select_related(
                    'assigned_to', 'branch',
                ),
            ).get(pk=int(job_card_id))
        except (TypeError, ValueError, JobCard.DoesNotExist):
            return JsonResponse(
                {'error': 'Select an accessible job card.'}, status=400,
            )

    try:
        amount = employee_payable_amount(
            employee, branch, business_date, compensation_type,
            job_card=job_card,
        )
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    return JsonResponse({'amount': str(amount)})


@login_required
def approve_expense(request, pk):
    exp = get_object_or_404(scope_queryset(request.user, Expense.objects.all()), pk=pk)
    if request.user.is_manager_or_admin():
        exp.status = 'approved'
        exp.approved_by = request.user
        exp.save()
        messages.success(request, f'Expense of UGX {exp.amount:,.0f} approved.')
    else:
        messages.error(request, 'Only managers can approve expenses.')
    return redirect('expenses:list')


class ExpenseCategoryForm(forms.ModelForm):
    class Meta:
        model = ExpenseCategory
        fields = ['name', 'description', 'is_active']
        widgets = {'description': forms.Textarea(attrs={'rows': 2})}


@manager_or_admin_required
def category_list(request):
    categories = ExpenseCategory.objects.all().order_by('name')
    page_obj = paginate_queryset(request, categories, per_page=50)
    return render(request, 'expenses/category_list.html', {'categories': page_obj, 'page_obj': page_obj})


@login_required
def category_create(request):
    if request.method == 'POST':
        # Check if it's an AJAX request
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            from django.http import JsonResponse
            name = request.POST.get('name', '').strip()
            description = request.POST.get('description', '').strip()
            is_active = request.POST.get('is_active') == 'true'
            
            if not name:
                return JsonResponse({'success': False, 'error': 'Category name is required'})
            
            if ExpenseCategory.objects.filter(name=name).exists():
                return JsonResponse({'success': False, 'error': 'Category with this name already exists'})
            
            category = ExpenseCategory.objects.create(
                name=name,
                description=description,
                is_active=is_active
            )
            return JsonResponse({
                'success': True,
                'category': {
                    'id': category.pk,
                    'name': category.name,
                    'description': category.description
                }
            })
        
        # Regular form submission
        if not request.user.is_manager_or_admin():
            messages.error(request, 'Only managers can manage categories.')
            return redirect('expenses:list')
        
        form = ExpenseCategoryForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Expense category created.')
            return redirect('expenses:category_list')
    else:
        if not request.user.is_manager_or_admin():
            messages.error(request, 'Only managers can manage categories.')
            return redirect('expenses:list')
        form = ExpenseCategoryForm()
    return render(request, 'expenses/category_form.html', {'form': form, 'action': 'Create'})


@manager_or_admin_required
def category_edit(request, pk):
    cat = get_object_or_404(ExpenseCategory, pk=pk)
    if request.method == 'POST':
        form = ExpenseCategoryForm(request.POST, instance=cat)
        if form.is_valid():
            form.save()
            messages.success(request, 'Category updated.')
            return redirect('expenses:category_list')
    else:
        form = ExpenseCategoryForm(instance=cat)
    return render(request, 'expenses/category_form.html', {'form': form, 'action': 'Edit', 'category': cat})


@manager_or_admin_required
def category_delete(request, pk):
    cat = get_object_or_404(ExpenseCategory, pk=pk)
    if request.method == 'POST':
        cat.delete()
        messages.success(request, 'Category deleted.')
        return redirect('expenses:category_list')
    return render(request, 'expenses/category_confirm_delete.html', {'category': cat})
