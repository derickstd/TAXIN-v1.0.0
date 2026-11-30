from decimal import Decimal

from django import forms
from django.db.models import Q
from django.utils import timezone

from billing.models import (
    BranchDailySummary, BranchDailyTransaction, OtherIncome, Payment,
)
from expenses.models import (
    EmployeeCompensation, Expense, ExpenseCategory,
)
from expenses.payroll import employee_payable_amount, payroll_employee_queryset
from core.branch_access import scope_queryset
from core.models import User
from services.models import JobCard
from .models import BranchAccountTransfer, BranchBalanceSheetEntry


class BranchCategorySelectionField(forms.ChoiceField):
    def valid_value(self, value):
        return (
            super().valid_value(value)
            or value in dict(BranchDailyTransaction.CATEGORY)
        )


class ExpenseCategorySelectionField(forms.ChoiceField):
    def valid_value(self, value):
        return super().valid_value(value) or str(value).isdigit()


class BranchDailySummaryForm(forms.ModelForm):
    class Meta:
        model = BranchDailySummary
        fields = [
            'branch', 'business_date', 'opening_balance', 'cash_inflow',
            'cash_outflow', 'closing_balance', 'notes',
        ]
        widgets = {
            'business_date': forms.DateInput(attrs={'type': 'date'}),
            'opening_balance': forms.NumberInput(attrs={
                'min': '0', 'step': '0.01', 'placeholder': 'e.g. 1,000,000',
            }),
            'cash_inflow': forms.NumberInput(attrs={
                'min': '0', 'step': '0.01', 'placeholder': 'e.g. 250,000',
            }),
            'cash_outflow': forms.NumberInput(attrs={
                'min': '0', 'step': '0.01', 'placeholder': 'e.g. 50,000',
            }),
            'closing_balance': forms.NumberInput(attrs={
                'min': '0', 'step': '0.01', 'placeholder': 'e.g. 1,200,000',
            }),
            'notes': forms.Textarea(attrs={'rows': 3}),
        }

    def __init__(self, *args, branches, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = branches
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'
        if (
            not self.is_bound
            and not self.initial.get('branch')
            and not self.instance.pk
            and self.fields['branch'].queryset.count() == 1
        ):
            self.fields['branch'].initial = self.fields['branch'].queryset.first()
        self.fields['notes'].required = False
        for field in ('opening_balance', 'cash_inflow', 'cash_outflow', 'closing_balance'):
            self.fields[field].min_value = 0

    def clean_business_date(self):
        business_date = self.cleaned_data['business_date']
        if business_date > timezone.localdate():
            raise forms.ValidationError('A daily summary cannot be dated in the future.')
        return business_date


class BranchDailyTransactionForm(forms.ModelForm):
    category = BranchCategorySelectionField(required=True)
    expense_category = ExpenseCategorySelectionField(required=False)
    payment_method = forms.ChoiceField(
        choices=Expense.METHOD,
        required=False,
        initial='cash',
    )
    supplier = forms.CharField(max_length=200, required=False)
    employee = forms.ModelChoiceField(
        queryset=User.objects.none(), required=False, widget=forms.HiddenInput,
    )
    compensation_type = forms.ChoiceField(
        choices=[('', 'Select salary, allowance, or commission...')]
        + BranchDailyTransaction.COMPENSATION_TYPE,
        required=False,
        widget=forms.RadioSelect,
    )

    class Meta:
        model = BranchDailyTransaction
        fields = [
            'branch', 'business_date', 'direction', 'category',
            'expense_category', 'employee', 'compensation_type', 'job_card',
            'description', 'payment_method', 'supplier',
            'account', 'amount', 'reference',
        ]
        widgets = {
            'business_date': forms.DateInput(attrs={'type': 'date'}),
            'description': forms.TextInput(attrs={
                'maxlength': '255',
                'placeholder': 'What was received or paid?',
            }),
            'amount': forms.NumberInput(attrs={
                'min': '0.01',
                'step': '0.01',
                'placeholder': 'e.g. 50,000 UGX',
            }),
            'reference': forms.TextInput(attrs={
                'maxlength': '100',
                'placeholder': 'Receipt or transaction reference (optional)',
            }),
            'supplier': forms.TextInput(attrs={
                'maxlength': '200',
                'autocomplete': 'off',
                'placeholder': 'Supplier name',
            }),
        }

    def __init__(
        self, *args, branches, expense_only=False,
        require_branch_selection=False, user=None, **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.expense_only = expense_only
        self.require_branch_selection = require_branch_selection
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'
        self.fields['branch'].queryset = branches.filter(external_reporting=True)
        branch_id = (
            self.data.get(self.add_prefix('branch'))
            if self.is_bound
            else self.initial.get('branch') or self.instance.branch_id
        )
        selected_branch = self.fields['branch'].queryset.filter(
            pk=getattr(branch_id, 'pk', branch_id) or None,
        ).first()
        employees = (
            payroll_employee_queryset(user, branch=selected_branch).order_by(
                'first_name', 'last_name', 'username',
            ) if user else User.objects.none()
        )
        self.fields['employee'].queryset = employees
        job_cards = JobCard.objects.select_related('assigned_to', 'branch')
        if selected_branch:
            job_cards = job_cards.filter(branch=selected_branch)
        else:
            job_cards = scope_queryset(user, job_cards) if user else job_cards.none()
        self.fields['job_card'].queryset = job_cards
        self.fields['job_card'].required = False
        self.fields['job_card'].widget.attrs.update({
            'class': 'form-control s2',
            'data-ph': 'Select job card for commission...',
        })
        employee_choices = [
            (
                f'employee:{employee.pk}',
                employee.get_full_name() or employee.username,
            )
            for employee in employees
        ]
        if expense_only:
            self.fields['payment_method'].required = False
            self.fields['payment_method'].widget.attrs.update({
                'class': 'form-control',
            })
            self.fields['supplier'].widget.attrs.update({
                'class': 'form-control',
                'list': 'creditSupplierOptions',
            })
            self.fields['account'].required = False
            expense_categories = ExpenseCategory.objects.filter(is_active=True)
            if self.instance.pk and self.instance.expense_category_id:
                expense_categories = ExpenseCategory.objects.filter(
                    Q(is_active=True) | Q(pk=self.instance.expense_category_id),
                )
            self.fields['expense_category'].queryset = expense_categories.order_by('name')
            category_choices = [
                (f'category:{category.pk}', category.name)
                for category in self.fields['expense_category'].queryset
            ]
            self.fields['expense_category'].choices = [
                ('', 'Select a category or employee...'),
                ('Expense categories', category_choices),
                ('Employees', employee_choices),
            ]
            self.fields['expense_category'].required = not self.instance.pk
            self.fields['expense_category'].widget.attrs.update({
                'class': 'form-control s2',
                'data-ph': 'Search categories or employees...',
            })
            self.fields['direction'].widget = forms.HiddenInput()
            self.fields['category'].widget = forms.HiddenInput()
            self.fields['category'].initial = 'operating_expense'
            self.fields['account'].widget.attrs.update({
                'class': 'form-control s2',
                'data-ph': 'Search accounts…',
            })
        else:
            self.fields.pop('expense_category')
            self.fields.pop('payment_method')
            self.fields.pop('supplier')
        categories = list(BranchDailyTransaction.CATEGORY)
        if expense_only:
            categories = [
                choice for choice in categories
                if BranchDailyTransaction.CATEGORY_DIRECTIONS.get(choice[0]) == 'outflow'
            ]
        self.fields['category'].choices = [
            ('', 'Select a category or employee...'),
            ('Transaction categories', [
                (f'category:{value}', label) for value, label in categories
            ]),
            ('Employees', employee_choices),
        ]
        self.fields['category'].widget.attrs.update({
            'class': 'form-control s2',
            'data-ph': 'Search categories or employees...',
        })
        if expense_only:
            self.fields['category'].choices = [
                ('operating_expense', 'Operating expense'),
            ]
        if self.instance.pk:
            if self.instance.employee_id:
                selection = f'employee:{self.instance.employee_id}'
                if expense_only:
                    self.initial['expense_category'] = selection
                else:
                    self.initial['category'] = selection
            elif self.instance.expense_category_id and expense_only:
                self.initial['expense_category'] = (
                    f'category:{self.instance.expense_category_id}'
                )
            elif not expense_only:
                self.initial['category'] = f'category:{self.instance.category}'
        if (
            not require_branch_selection
            and not self.is_bound
            and not self.initial.get('branch')
            and self.fields['branch'].queryset.count() == 1
        ):
            self.fields['branch'].initial = self.fields['branch'].queryset.first()

    def clean_business_date(self):
        business_date = self.cleaned_data['business_date']
        if business_date > timezone.localdate():
            raise forms.ValidationError('A transaction cannot be dated in the future.')
        return business_date

    def clean_supplier(self):
        return ' '.join(self.cleaned_data.get('supplier', '').split())

    def clean_direction(self):
        direction = self.cleaned_data['direction']
        if self.expense_only and direction != 'outflow':
            raise forms.ValidationError('Expense entries must record money out.')
        return direction

    def clean_category(self):
        category = self.cleaned_data['category']
        if category.startswith('employee:'):
            self.selected_employee = self._get_employee(category)
            return 'operating_expense'
        if category.startswith('category:'):
            category = category.split(':', 1)[1]
        if category not in dict(BranchDailyTransaction.CATEGORY):
            raise forms.ValidationError('Select a valid transaction category.')
        if self.expense_only and category != 'operating_expense':
            raise forms.ValidationError('Branch expenses must be recorded as operating expenses.')
        return category

    def clean_expense_category(self):
        selected = self.cleaned_data.get('expense_category')
        if not selected:
            return None
        if selected.startswith('employee:'):
            self.selected_employee = self._get_employee(selected)
            return None
        if selected.startswith('category:'):
            selected = selected.split(':', 1)[1]
        try:
            return self.fields['expense_category'].queryset.get(
                pk=int(selected),
            )
        except (ValueError, ExpenseCategory.DoesNotExist) as exc:
            raise forms.ValidationError('Select an active expense category.') from exc

    def _get_employee(self, value):
        try:
            return self.fields['employee'].queryset.get(
                pk=int(value.split(':', 1)[1]),
            )
        except (ValueError, User.DoesNotExist) as exc:
            raise forms.ValidationError('Select an available employee.') from exc

    def clean(self):
        cleaned_data = super().clean()
        employee = getattr(self, 'selected_employee', None)
        cleaned_data['employee'] = employee
        compensation_type = cleaned_data.get('compensation_type')
        if employee and not compensation_type:
            self.add_error(
                'compensation_type',
                'Choose salary, allowance, or commission for this employee.',
            )
        elif compensation_type and not employee:
            self.add_error(
                'employee',
                'Select an employee for this compensation payment.',
            )
        if employee:
            if cleaned_data.get('direction') != 'outflow':
                self.add_error(
                    'direction',
                    'Employee pay must be recorded as money out.',
                )
            cleaned_data['category'] = 'operating_expense'
            cleaned_data['expense_category'] = None
            try:
                compensation = employee.compensation_config
            except EmployeeCompensation.DoesNotExist:
                compensation = None
            if (
                compensation_type == 'salary' and compensation
                and compensation.salary_mode == 'percentage'
                and not cleaned_data.get('branch')
            ):
                self.add_error(
                    'branch',
                    'A branch is required to calculate percentage-based salary.',
                )
            if compensation_type == 'commission':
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
                    job_card.branch_id
                    and cleaned_data.get('branch')
                    and job_card.branch_id != cleaned_data['branch'].pk
                ):
                    self.add_error(
                        'job_card',
                        'The selected job card belongs to a different branch.',
                    )
                else:
                    try:
                        commission_due = employee_payable_amount(
                            employee,
                            cleaned_data.get('branch'),
                            cleaned_data['business_date'],
                            'commission',
                            job_card=job_card,
                            exclude_ledger_transaction_id=self.instance.pk,
                        )
                    except ValueError as exc:
                        self.add_error('job_card', str(exc))
                    else:
                        amount = cleaned_data.get('amount')
                        if amount is not None and amount > commission_due:
                            self.add_error(
                                'amount',
                                'Commission payment exceeds the unpaid amount for this job card.',
                            )
        if self.expense_only:
            cleaned_data['category'] = 'operating_expense'
            if not cleaned_data.get('payment_method'):
                cleaned_data['payment_method'] = 'cash'
            if (
                cleaned_data.get('payment_method') == 'credit'
                and not cleaned_data.get('supplier')
            ):
                self.add_error(
                    'supplier',
                    'Enter the supplier for a credit expense.',
                )
            elif (
                cleaned_data.get('payment_method') != 'credit'
                and not cleaned_data.get('account')
            ):
                self.add_error(
                    'account',
                    'Select the account used to pay this expense.',
                )
            if (
                not employee
                and not cleaned_data.get('expense_category')
                and not self.instance.pk
            ):
                self.add_error(
                    'expense_category',
                    'Select an expense category or employee.',
                )
        return cleaned_data


class LedgerPaymentEditForm(forms.ModelForm):
    amount = forms.DecimalField(
        min_value=Decimal('0.01'), max_digits=15, decimal_places=2,
        widget=forms.NumberInput(attrs={
            'min': '0.01', 'step': '0.01', 'placeholder': 'e.g. 50,000',
        }),
    )

    class Meta:
        model = Payment
        fields = ['amount', 'payment_date', 'method', 'reference', 'notes']
        widgets = {
            'amount': forms.NumberInput(attrs={
                'min': '0.01', 'step': '0.01', 'placeholder': 'e.g. 50,000',
            }),
            'payment_date': forms.DateInput(attrs={'type': 'date'}),
            'reference': forms.TextInput(attrs={'maxlength': '100'}),
            'notes': forms.Textarea(attrs={'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'


class LedgerOtherIncomeEditForm(forms.ModelForm):
    amount = forms.DecimalField(
        min_value=Decimal('0.01'), max_digits=15, decimal_places=2,
        widget=forms.NumberInput(attrs={
            'min': '0.01', 'step': '0.01', 'placeholder': 'e.g. 50,000',
        }),
    )

    class Meta:
        model = OtherIncome
        fields = [
            'source_name', 'category', 'amount', 'income_date',
            'collection_method', 'reference', 'description',
        ]
        widgets = {
            'amount': forms.NumberInput(attrs={
                'min': '0.01', 'step': '0.01', 'placeholder': 'e.g. 50,000',
            }),
            'income_date': forms.DateInput(attrs={'type': 'date'}),
            'reference': forms.TextInput(attrs={'maxlength': '100'}),
            'description': forms.Textarea(attrs={'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'


class LedgerExpenseEditForm(forms.ModelForm):
    amount = forms.DecimalField(
        min_value=Decimal('0.01'), max_digits=12, decimal_places=2,
        widget=forms.NumberInput(attrs={
            'min': '0.01', 'step': '0.01', 'placeholder': 'e.g. 50,000',
        }),
    )

    class Meta:
        model = Expense
        fields = [
            'expense_date', 'category', 'description', 'amount',
            'payment_method', 'reference',
        ]
        widgets = {
            'expense_date': forms.DateInput(attrs={'type': 'date'}),
            'amount': forms.NumberInput(attrs={
                'min': '0.01', 'step': '0.01', 'placeholder': 'e.g. 50,000',
            }),
            'description': forms.Textarea(attrs={'rows': 3}),
            'reference': forms.TextInput(attrs={'maxlength': '100'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].queryset = ExpenseCategory.objects.order_by('name')
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'


class BranchBalanceSheetEntryForm(forms.ModelForm):
    class Meta:
        model = BranchBalanceSheetEntry
        fields = ['branch', 'as_of_date', 'category', 'account_name', 'amount', 'notes']
        widgets = {
            'as_of_date': forms.DateInput(attrs={'type': 'date'}),
            'account_name': forms.TextInput(attrs={'maxlength': '120'}),
            'amount': forms.NumberInput(attrs={
                'min': '0', 'step': '0.01', 'placeholder': 'e.g. 1,000,000',
            }),
            'notes': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, branches, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = branches
        self.fields['as_of_date'].initial = timezone.localdate()
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'
        self.fields['notes'].required = False

    def clean_account_name(self):
        category = self.cleaned_data.get('category')
        standard_names = {
            'cash_on_hand': 'Cash at hand',
            'bank_deposit': 'Bank deposits',
            'mobile_money': 'Mobile money',
        }
        return standard_names.get(
            category, self.cleaned_data['account_name'].strip(),
        )


class BranchAccountTransferForm(forms.ModelForm):
    bank_charges = forms.DecimalField(
        required=False,
        min_value=0,
        max_digits=12,
        decimal_places=2,
        label='Bank charges',
        help_text='Optional bank fee, recorded separately as an expense.',
        widget=forms.NumberInput(attrs={
            'min': '0',
            'step': '0.01',
            'placeholder': 'e.g. 1,500',
            'data-money-input': 'true',
        }),
    )

    class Meta:
        model = BranchAccountTransfer
        fields = [
            'branch', 'transfer_date', 'source_account', 'destination_account',
            'amount', 'description', 'reference',
        ]
        widgets = {
            'transfer_date': forms.DateInput(attrs={'type': 'date'}),
            'amount': forms.NumberInput(attrs={
                'min': '0.01', 'step': '0.01', 'placeholder': 'e.g. 500,000',
            }),
            'description': forms.TextInput(attrs={'maxlength': '255'}),
            'reference': forms.TextInput(attrs={'maxlength': '100'}),
        }

    def __init__(self, *args, branches, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = branches
        self.fields['transfer_date'].initial = timezone.localdate()
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'
        self.fields['reference'].required = False

    def clean(self):
        cleaned_data = super().clean()
        source_account = cleaned_data.get('source_account')
        destination_account = cleaned_data.get('destination_account')
        if source_account and destination_account:
            if source_account == destination_account:
                self.add_error(
                    'destination_account',
                    'Choose an account different from the source account.',
                )
            elif 'bank' not in (source_account, destination_account):
                raise forms.ValidationError(
                    'An account transfer must move money to or from the bank.',
                )
        return cleaned_data


class BranchAccountTransferEditForm(forms.ModelForm):
    class Meta:
        model = BranchAccountTransfer
        fields = [
            'branch', 'transfer_date', 'source_account', 'destination_account',
            'amount', 'description', 'reference',
        ]
        widgets = {
            'transfer_date': forms.DateInput(attrs={'type': 'date'}),
            'amount': forms.NumberInput(attrs={
                'min': '0.01', 'step': '0.01', 'placeholder': 'e.g. 500,000',
            }),
            'description': forms.TextInput(attrs={'maxlength': '255'}),
            'reference': forms.TextInput(attrs={'maxlength': '100'}),
        }

    def __init__(self, *args, branches, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['branch'].queryset = branches
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'
        self.fields['reference'].required = False
