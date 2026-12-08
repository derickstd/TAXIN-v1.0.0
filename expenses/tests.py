from datetime import date
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from unittest.mock import patch

from billing.models import BranchDailyTransaction
from clients.models import Client
from core.models import Branch, Company, User
from expenses.models import (
    EmployeeBranchPayTerms, EmployeeCompensation, Expense, ExpenseCategory,
    EmployeeServiceCommissionRate, ExpenseApprovalSettings,
    ExpenseCreditPayment,
)
from expenses.utils import should_require_approval
from expenses.views import ExpenseForm
from documents.forms import BranchDailyTransactionForm
from services.models import JobCard, JobCardLineItem, ServiceType
from expenses.payroll import employee_payable_amount
from core.branch_reporting import branch_cash_summary


class DefaultExpenseCategoryMigrationTests(TestCase):
    def test_standard_expense_categories_are_available(self):
        office_rent = ExpenseCategory.objects.get(name='Office Rent')
        self.assertTrue(
            ExpenseCategory.objects.filter(
                name='Drawing',
                is_active=True,
            ).exists(),
        )
        user = User.objects.create_user(username='category-form-user')
        category_groups = dict(ExpenseForm(user=user).fields['category'].choices)
        self.assertIn(
            (f'category:{office_rent.pk}', 'Office Rent'),
            category_groups['Expense categories'],
        )


class ExpenseApprovalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='expense_user', password='pass123')
        self.category = ExpenseCategory.objects.create(name='Test Category', approval_required=True, is_active=True)
        self.settings = ExpenseApprovalSettings.objects.get_or_create(pk=1)[0]
        self.settings.auto_approve_under_amount = Decimal('0.00')
        self.settings.save()

    def test_paid_expense_for_external_branch_creates_one_linked_ledger_entry(self):
        company = Company.objects.create(
            name='External Expense Co',
            slug='external-expense-co',
        )
        branch = Branch.objects.create(
            company=company,
            name='External Branch',
            external_reporting=True,
        )
        expense = Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Office supplies',
            amount=Decimal('125.00'),
            payment_method='mobile_money',
            reference='SUP-125',
            status='approved',
            branch=branch,
            created_by=self.user,
        )

        entry = BranchDailyTransaction.objects.get(source_expense=expense)
        self.assertEqual(entry.branch, branch)
        self.assertEqual(entry.business_date, expense.expense_date)
        self.assertEqual(entry.direction, 'outflow')
        self.assertEqual(entry.category, 'operating_expense')
        self.assertEqual(entry.expense_category, self.category)
        self.assertEqual(entry.account, 'mobile_money')
        self.assertEqual(entry.amount, expense.amount)
        self.assertEqual(entry.entered_by, self.user)
        self.assertIn('SUP-125', entry.description)

        expense.amount = Decimal('150.00')
        expense.save()
        entry.refresh_from_db()
        self.assertEqual(entry.amount, Decimal('150.00'))
        self.assertEqual(
            BranchDailyTransaction.objects.filter(source_expense=expense).count(),
            1,
        )

    def test_credit_expense_is_not_recorded_as_cash_outflow_on_expense_date(self):
        company = Company.objects.create(
            name='Credit Expense Co',
            slug='credit-expense-co',
        )
        branch = Branch.objects.create(
            company=company,
            name='External Branch',
            external_reporting=True,
        )
        expense = Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Supplies on credit',
            amount=Decimal('125.00'),
            supplier='Office supplier',
            payment_method='credit',
            status='approved',
            branch=branch,
            created_by=self.user,
        )

        self.assertFalse(
            BranchDailyTransaction.objects.filter(source_expense=expense).exists(),
        )
        self.assertFalse(BranchDailyTransaction.objects.exists())

    def test_draft_external_expense_is_mirrored_when_submitted(self):
        company = Company.objects.create(
            name='Draft Expense Co',
            slug='draft-expense-co',
        )
        branch = Branch.objects.create(
            company=company,
            name='External Branch',
            external_reporting=True,
        )
        expense = Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Pending supplies',
            amount=Decimal('125.00'),
            status='draft',
            branch=branch,
            created_by=self.user,
        )
        self.assertFalse(BranchDailyTransaction.objects.exists())

        expense.status = 'submitted'
        expense.save()

        self.assertTrue(
            BranchDailyTransaction.objects.filter(source_expense=expense).exists(),
        )

    def test_paid_expense_for_internal_branch_is_not_mirrored(self):
        company = Company.objects.create(
            name='Internal Expense Co',
            slug='internal-expense-co',
        )
        branch = Branch.objects.create(
            company=company,
            name='Internal Branch',
            external_reporting=False,
        )
        expense = Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Internal office supplies',
            amount=Decimal('125.00'),
            status='approved',
            branch=branch,
            created_by=self.user,
        )

        self.assertFalse(
            BranchDailyTransaction.objects.filter(source_expense=expense).exists(),
        )

    def test_should_require_approval_when_category_requires_it(self):
        self.assertTrue(should_require_approval(self.category))

    def test_should_not_require_approval_when_category_not_required(self):
        self.category.approval_required = False
        self.category.save()
        self.assertFalse(should_require_approval(self.category))

    def test_should_not_require_approval_for_small_expense_threshold(self):
        self.settings.auto_approve_under_amount = Decimal('5000.00')
        self.settings.save()
        expense = Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Small expense',
            amount=Decimal('100.00'),
            paid_by=self.user,
            created_by=self.user,
            status='submitted',
        )
        self.assertFalse(should_require_approval(expense))

    def test_auto_approve_signal_on_submit(self):
        self.category.approval_required = False
        self.category.save()
        expense = Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Signal expense',
            amount=Decimal('1000.00'),
            paid_by=self.user,
            created_by=self.user,
            status='submitted',
        )
        expense.refresh_from_db()
        self.assertEqual(expense.status, 'approved')

    def test_superuser_can_approve_submitted_expense(self):
        superuser = User.objects.create_superuser(username='superadmin', password='pass123', email='super@example.com')
        expense = Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Needs approval',
            amount=Decimal('1000.00'),
            paid_by=self.user,
            created_by=self.user,
            status='submitted',
        )
        self.client.force_login(superuser)
        response = self.client.post(f'/expenses/{expense.pk}/approve/')
        expense.refresh_from_db()
        self.assertEqual(expense.status, 'approved')
        self.assertEqual(expense.approved_by, superuser)
        self.assertEqual(response.status_code, 302)

    def test_expense_list_uses_finance_breadcrumb_and_filter_card_actions(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('expenses:list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<li><a href="{reverse("billing:list")}">Finance</a></li>',
        )
        self.assertContains(response, '<li class="active" aria-current="page">Expenses</li>')
        self.assertContains(
            response,
            f'href="{reverse("expenses:vendor_report")}" class="btn btn-outline"',
        )
        self.assertContains(response, 'Vendor Reports')
        self.assertNotContains(response, '<div class="page-header">')
        self.assertContains(response, 'Manage Categories')
        self.assertContains(response, 'Log Expense')
        html = response.content.decode()
        filter_card_start = html.index('aria-label="Expense search and filters"')
        filter_card_end = html.index('</section>', filter_card_start)
        actions_position = html.index('Manage Categories')
        self.assertLess(filter_card_start, actions_position)
        self.assertLess(actions_position, filter_card_end)

    def test_expense_entry_uses_the_users_branch_workspace(self):
        company = Company.objects.create(name='Expense Branch Co', slug='expense-branch')
        branch = Branch.objects.create(company=company, name='TAXMAN')
        self.user.company = company
        self.user.branch = branch
        self.user.save(update_fields=['company', 'branch'])
        self.client.force_login(self.user)

        page = self.client.get(reverse('expenses:create'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'class="floating-expense-button"')
        self.assertContains(page, 'Record an expense for TAXMAN')

        response = self.client.post(reverse('expenses:create'), {
            'expense_date': date.today().isoformat(),
            'category': self.category.pk,
            'description': 'Branch workspace expense',
            'amount': '25000',
            'payment_method': 'cash',
        })

        self.assertEqual(response.status_code, 302)
        expense = Expense.objects.get(description='Branch workspace expense')
        self.assertEqual(expense.branch, branch)

    def test_expense_categories_are_available_in_each_branch(self):
        company = Company.objects.create(name='Shared Categories Co', slug='shared-categories')
        branch = Branch.objects.create(company=company, name='PRIME FOCUS')
        user = User.objects.create_user(
            username='prime-focus-expense-user',
            password='pass1234',
            role='tax_officer',
            company=company,
            branch=branch,
        )

        form = ExpenseForm(user=user)

        employee_choices = dict(form.fields['category'].choices)['Employees']
        category_choices = dict(form.fields['category'].choices)['Expense categories']
        self.assertIn((f'category:{self.category.pk}', self.category.name), category_choices)
        self.assertIn(
            (f'employee:{user.pk}', user.get_full_name() or user.username),
            employee_choices,
        )

    def test_manager_can_select_company_employee_with_global_pay_settings(self):
        company = Company.objects.create(
            name='Global Pay Co', slug='global-pay-co',
        )
        employee_branch = Branch.objects.create(
            company=company, name='TAXMAN',
        )
        other_branch = Branch.objects.create(
            company=company, name='ABA UGANDA',
        )
        employee = User.objects.create_user(
            username='globally-configured-employee',
            password='pass1234',
            role='tax_officer',
            company=company,
            branch=employee_branch,
        )
        branch_manager = User.objects.create_user(
            username='aba-expense-manager',
            password='pass1234',
            role='manager',
            company=company,
            branch=other_branch,
        )
        EmployeeCompensation.objects.create(
            employee=employee,
            salary_amount=Decimal('500000'),
        )

        self.client.force_login(branch_manager)
        response = self.client.get(reverse('expenses:create'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'value="employee:{employee.pk}"')
        self.assertContains(
            response, f'value="category:{self.category.pk}"',
        )

    def test_invalid_expense_submission_shows_errors_and_preserves_input(self):
        self.client.force_login(self.user)

        response = self.client.post(reverse('expenses:create'), {
            'expense_date': date.today().isoformat(),
            'category': self.category.pk,
            'description': 'Expense that needs correction',
            'amount': 'not-a-number',
            'payment_method': 'cash',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Please correct the highlighted fields before saving.')
        self.assertContains(response, 'Enter a number.')
        self.assertContains(
            response,
            'name="amount" value="not-a-number" class="form-control is-invalid" aria-invalid="true"',
        )
        self.assertContains(response, 'Expense that needs correction')
        self.assertFalse(Expense.objects.exists())

    def test_external_branch_expense_entry_opens_daily_total_form(self):
        company = Company.objects.create(name='External Expense Co', slug='external-expense')
        branch = Branch.objects.create(
            company=company, name='PRIME FOCUS', external_reporting=True,
        )
        self.user.company = company
        self.user.branch = branch
        self.user.save(update_fields=['company', 'branch'])
        self.client.force_login(self.user)

        response = self.client.get(reverse('expenses:create'))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'],
            f"{reverse('documents:branch_daily_expense')}?branch={branch.pk}"
            '&open=transaction&direction=outflow&category=operating_expense',
        )
        self.assertFalse(Expense.objects.exists())


class EmployeeSalaryTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(
            name='Payroll Co', slug='payroll-co',
        )
        self.branch = Branch.objects.create(
            company=self.company, name='TAXMAN',
        )
        self.manager = User.objects.create_user(
            username='payroll-manager',
            password='pass1234',
            role='manager',
            company=self.company,
            branch=self.branch,
        )
        self.employee = User.objects.create_user(
            username='payroll-employee',
            password='pass1234',
            role='tax_officer',
            company=self.company,
            branch=self.branch,
            first_name='Pay',
            last_name='Employee',
        )
        self.category = ExpenseCategory.objects.create(
            name='Staff Costs',
            is_active=True,
        )

    def _expense_data(self, **overrides):
        data = {
            'expense_date': date.today().isoformat(),
            'category': f'employee:{self.employee.pk}',
            'description': 'Employee pay',
            'amount': '250000',
            'employee': self.employee.pk,
            'payment_method': 'cash',
        }
        data.update(overrides)
        return data

    def test_employee_expense_requires_salary_or_allowance(self):
        form = ExpenseForm(data=self._expense_data(), user=self.manager)

        self.assertFalse(form.is_valid())
        self.assertIn('compensation_type', form.errors)

    def test_employee_expense_saves_selected_type_and_amount(self):
        self.client.force_login(self.manager)

        response = self.client.post(
            reverse('expenses:create'),
            self._expense_data(compensation_type='allowance'),
        )

        self.assertRedirects(response, reverse('expenses:list'))
        expense = Expense.objects.get(description='Employee pay')
        self.assertEqual(expense.employee, self.employee)
        self.assertEqual(expense.compensation_type, 'allowance')

    def test_expense_form_exposes_configured_defaults_for_salary_and_allowance(self):
        EmployeeCompensation.objects.create(
            employee=self.employee,
            salary_amount=Decimal('450000'),
            allowance_amount=Decimal('75000'),
        )
        self.client.force_login(self.manager)

        response = self.client.get(reverse('expenses:create'))

        self.assertContains(response, f'value="employee:{self.employee.pk}"')
        salary_response = self.client.get(reverse('expenses:employee_payable'), {
            'employee': self.employee.pk,
            'type': 'salary',
            'date': date.today().isoformat(),
        })
        allowance_response = self.client.get(reverse('expenses:employee_payable'), {
            'employee': self.employee.pk,
            'type': 'allowance',
            'date': date.today().isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(salary_response.json()['amount'], '450000.00')
        self.assertEqual(allowance_response.json()['amount'], '75000.00')

    def test_percentage_salary_uses_selected_basis_for_current_month(self):
        EmployeeCompensation.objects.create(
            employee=self.employee,
            salary_mode='percentage',
            salary_percentage=Decimal('12.5'),
            percentage_basis='total_inflow',
        )
        totals = {
            'closing_cash': Decimal('700000'),
            'inflow': Decimal('800000'),
            'operating_profit': Decimal('200000'),
        }
        self.client.force_login(self.manager)

        with patch('expenses.payroll.branch_cash_summary', return_value=totals) as summary:
            response = self.client.get(reverse('expenses:employee_payable'), {
                'employee': self.employee.pk,
                'type': 'salary',
                'date': date.today().isoformat(),
            })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['amount'], '100000.00')
        summary.assert_called_once_with(
            self.branch, date.today().replace(day=1), date.today(),
        )

    def test_salary_report_totals_employee_expenses_in_current_branch(self):
        self.branch.external_reporting = True
        self.branch.save(update_fields=['external_reporting'])
        second_branch = Branch.objects.create(
            company=self.company, name='Other Branch',
        )
        other_employee = User.objects.create_user(
            username='other-branch-employee',
            password='pass1234',
            role='tax_officer',
            company=self.company,
            branch=second_branch,
        )
        Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Monthly salary',
            amount=Decimal('450000'),
            employee=self.employee,
            compensation_type='salary',
            paid_by=self.manager,
            created_by=self.manager,
            branch=self.branch,
        )
        Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Monthly allowance',
            amount=Decimal('25000'),
            employee=self.employee,
            compensation_type='allowance',
            paid_by=self.manager,
            created_by=self.manager,
            branch=self.branch,
        )
        Expense.objects.create(
            expense_date=date.today(),
            category=self.category,
            description='Other branch salary',
            amount=Decimal('600000'),
            employee=other_employee,
            compensation_type='salary',
            paid_by=self.manager,
            created_by=self.manager,
            branch=second_branch,
        )
        BranchDailyTransaction.objects.create(
            branch=self.branch,
            business_date=date.today(),
            direction='outflow',
            category='operating_expense',
            description='Ledger salary',
            amount=Decimal('100000'),
            employee=self.employee,
            compensation_type='salary',
            entered_by=self.manager,
        )
        self.client.force_login(self.manager)

        response = self.client.get(reverse('expenses:salary'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['salary_total'], Decimal('550000'))
        self.assertEqual(response.context['allowance_total'], Decimal('25000'))
        self.assertEqual(response.context['total'], Decimal('575000'))
        self.assertContains(response, 'Monthly salary')
        self.assertContains(response, 'Ledger salary')
        self.assertNotContains(response, 'Other branch salary')

    def test_salary_report_lists_employees_with_terms_at_current_branch(self):
        other_branch = Branch.objects.create(
            company=self.company, name='Other Branch',
        )
        moved_employee = User.objects.create_user(
            username='moved-payroll-employee',
            password='pass1234',
            role='tax_officer',
            company=self.company,
            branch=other_branch,
            first_name='Moved',
            last_name='Employee',
        )
        EmployeeBranchPayTerms.objects.create(
            employee=moved_employee,
            branch=self.branch,
            salary_amount=Decimal('500000'),
        )
        Expense.objects.create(
            expense_date=date.today(),
            description='Branch salary payment',
            amount=Decimal('500000'),
            employee=moved_employee,
            compensation_type='salary',
            paid_by=self.manager,
            created_by=self.manager,
            branch=self.branch,
        )
        self.client.force_login(self.manager)

        response = self.client.get(reverse('expenses:salary'))

        self.assertEqual(response.status_code, 200)
        self.assertIn(moved_employee, response.context['employees'])
        self.assertEqual(response.context['salary_total'], Decimal('500000'))
        self.assertContains(response, 'Branch salary payment')

    def test_salary_report_shows_monthly_salary_and_commission_estimates(self):
        today = timezone.localdate()
        EmployeeCompensation.objects.create(
            employee=self.employee,
            salary_amount=Decimal('450000'),
        )
        client = Client.objects.create(
            full_name='Estimate Client',
            phone_primary='0700000012',
            branch=self.branch,
        )
        service = ServiceType.objects.create(
            name='Estimate Service',
            category='miscellaneous',
        )
        job_card = JobCard.objects.create(
            client=client,
            assigned_to=self.employee,
            branch=self.branch,
        )
        JobCardLineItem.objects.create(
            job_card=job_card,
            service_type=service,
            negotiated_price=Decimal('100000'),
            status='handled_paid',
        )
        EmployeeServiceCommissionRate.objects.create(
            employee=self.employee,
            branch=self.branch,
            service_type=service,
            rate_mode='percentage',
            rate=Decimal('10'),
            is_active=True,
        )
        Expense.objects.create(
            expense_date=today,
            description='Salary already recorded',
            amount=Decimal('100000'),
            employee=self.employee,
            compensation_type='salary',
            paid_by=self.manager,
            created_by=self.manager,
            branch=self.branch,
            status='approved',
        )
        Expense.objects.create(
            expense_date=today,
            description='Commission already recorded',
            amount=Decimal('2500'),
            employee=self.employee,
            compensation_type='commission',
            job_card=job_card,
            paid_by=self.manager,
            created_by=self.manager,
            branch=self.branch,
            status='approved',
        )
        self.client.force_login(self.manager)

        response = self.client.get(reverse('expenses:salary'))

        estimate = response.context['pay_estimates'][0]
        self.assertEqual(estimate['salary_estimate'], Decimal('450000'))
        self.assertEqual(estimate['salary_recorded'], Decimal('100000'))
        self.assertEqual(estimate['salary_balance'], Decimal('350000'))
        self.assertEqual(estimate['commission_estimate'], Decimal('10000.00'))
        self.assertEqual(estimate['commission_recorded'], Decimal('2500'))
        self.assertEqual(estimate['commission_balance'], Decimal('7500.00'))
        self.assertContains(response, 'Estimated pay')

    def test_salary_report_is_limited_to_manager_or_admin(self):
        self.client.force_login(self.employee)

        response = self.client.get(reverse('expenses:salary'))

        self.assertRedirects(response, reverse('dashboard:index'))

    def test_staff_cannot_update_employee_compensation_settings(self):
        self.client.force_login(self.employee)

        response = self.client.post(reverse('core:settings'), {
            'settings_action': 'save_employee_pay',
        })

        self.assertRedirects(response, reverse('dashboard:index'))
        self.assertFalse(
            EmployeeCompensation.objects.filter(employee=self.employee).exists(),
        )

    def test_my_settings_saves_compensation_defaults_for_scoped_employees(self):
        service = ServiceType.objects.create(
            name='Settings Commission Service',
            category='miscellaneous',
        )
        self.client.force_login(self.manager)
        settings_response = self.client.get(reverse('core:settings'))
        self.assertContains(settings_response, 'class="page-header"')
        self.assertContains(settings_response, 'Profile')
        self.assertContains(settings_response, 'css/settings.css')
        groups = settings_response.context['employee_pay_groups']
        formset = settings_response.context['employee_pay_formset']
        commission_formset = settings_response.context[
            'employee_commission_formset'
        ]
        payload = {
            'settings_action': 'save_employee_pay',
            'employee_pay-TOTAL_FORMS': str(formset.total_form_count()),
            'employee_pay-INITIAL_FORMS': str(formset.initial_form_count()),
            'employee_pay-MIN_NUM_FORMS': '0',
            'employee_pay-MAX_NUM_FORMS': str(formset.max_num),
            'employee_commission-TOTAL_FORMS': str(
                commission_formset.total_form_count(),
            ),
            'employee_commission-INITIAL_FORMS': str(
                commission_formset.initial_form_count(),
            ),
            'employee_commission-MIN_NUM_FORMS': '0',
            'employee_commission-MAX_NUM_FORMS': str(
                commission_formset.max_num,
            ),
        }
        employee_index = None
        for index, group in enumerate(groups):
            employee = group['employee']
            payload[f'employee_pay-{index}-employee'] = str(employee.pk)
            payload[f'employee_pay-{index}-branch'] = str(group['branch'].pk)
            payload[f'employee_pay-{index}-salary_mode'] = 'standard'
            payload[f'employee_pay-{index}-salary_amount'] = '450000'
            payload[f'employee_pay-{index}-salary_percentage'] = '10'
            payload[f'employee_pay-{index}-percentage_basis'] = 'net_cash'
            payload[f'employee_pay-{index}-allowance_amount'] = '75000'
            if employee.pk == self.employee.pk:
                employee_index = index

        self.assertIsNotNone(employee_index)
        for index, commission_form in enumerate(commission_formset.forms):
            payload[f'employee_commission-{index}-employee'] = str(
                commission_form.initial['employee'],
            )
            payload[f'employee_commission-{index}-branch'] = str(
                commission_form.initial['branch'],
            )
            if (
                int(commission_form.initial['employee']) == self.employee.pk
                and int(commission_form.initial['branch']) == self.branch.pk
            ):
                payload[f'employee_commission-{index}-service_type'] = str(
                    service.pk,
                )
                payload[f'employee_commission-{index}-rate_mode'] = 'percentage'
                payload[f'employee_commission-{index}-rate'] = '12.5'
                payload[f'employee_commission-{index}-is_active'] = 'on'
            else:
                payload[f'employee_commission-{index}-service_type'] = ''
                payload[f'employee_commission-{index}-rate_mode'] = 'percentage'
                payload[f'employee_commission-{index}-rate'] = '0'
        response = self.client.post(reverse('core:settings'), payload)

        self.assertRedirects(response, reverse('core:settings'))
        compensation = EmployeeBranchPayTerms.objects.get(
            employee=self.employee, branch=self.branch,
        )
        self.assertEqual(compensation.salary_amount, Decimal('450000'))
        self.assertEqual(compensation.allowance_amount, Decimal('75000'))
        self.assertEqual(compensation.salary_percentage, Decimal('10'))
        commission = EmployeeServiceCommissionRate.objects.get(
            employee=self.employee, branch=self.branch, service_type=service,
        )
        self.assertTrue(commission.is_active)
        self.assertEqual(commission.rate, Decimal('12.5'))

    def test_branch_pay_terms_are_independent_when_employee_moves(self):
        other_branch = Branch.objects.create(
            company=self.company, name='PRIME FOCUS',
        )
        EmployeeBranchPayTerms.objects.create(
            employee=self.employee, branch=self.branch,
            salary_amount=Decimal('400000'),
        )
        EmployeeBranchPayTerms.objects.create(
            employee=self.employee, branch=other_branch,
            salary_amount=Decimal('525000'),
        )
        self.employee.branch = other_branch
        self.employee.save(update_fields=['branch'])
        self.employee.refresh_from_db()

        self.assertEqual(
            employee_payable_amount(
                self.employee, self.branch, date.today(), 'salary',
            ),
            Decimal('400000'),
        )
        self.assertEqual(
            employee_payable_amount(
                self.employee, other_branch, date.today(), 'salary',
            ),
            Decimal('525000'),
        )

    def test_company_admin_can_configure_terms_for_each_employee_branch(self):
        other_branch = Branch.objects.create(
            company=self.company, name='PRIME FOCUS',
        )
        admin = User.objects.create_user(
            username='payroll-admin',
            password='pass1234',
            role='admin',
            company=self.company,
            branch=self.branch,
        )
        self.client.force_login(admin)

        response = self.client.get(reverse('core:settings'))

        self.assertEqual(response.status_code, 200)
        employee_branches = {
            group['branch'].pk
            for group in response.context['employee_pay_groups']
            if group['employee'].pk == self.employee.pk
        }
        self.assertEqual(employee_branches, {self.branch.pk, other_branch.pk})

    def test_superuser_pay_settings_keep_employees_in_their_own_company(self):
        other_company = Company.objects.create(
            name='Second Payroll Co', slug='second-payroll-co',
        )
        other_branch = Branch.objects.create(
            company=other_company, name='SECOND BRANCH',
        )
        other_employee = User.objects.create_user(
            username='second-company-employee',
            password='pass1234',
            company=other_company,
            branch=other_branch,
        )
        superuser = User.objects.create_superuser(
            username='payroll-superuser',
            email='payroll-superuser@example.com',
            password='pass1234',
        )
        self.client.force_login(superuser)

        response = self.client.get(reverse('core:settings'))

        self.assertEqual(response.status_code, 200)
        employee_branches = {
            group['branch'].pk
            for group in response.context['employee_pay_groups']
            if group['employee'].pk == other_employee.pk
        }
        self.assertEqual(employee_branches, {other_branch.pk})

    def test_commission_uses_handled_paid_task_rates_and_remaining_payout(self):
        client = Client.objects.create(
            full_name='Commission Test Client',
            phone_primary='0700000000',
            branch=self.branch,
        )
        percentage_service = ServiceType.objects.create(
            name='Commission Percentage Service',
            category='miscellaneous',
        )
        fixed_service = ServiceType.objects.create(
            name='Commission Fixed Service',
            category='miscellaneous',
        )
        excluded_service = ServiceType.objects.create(
            name='Commission Excluded Service',
            category='miscellaneous',
        )
        job_card = JobCard.objects.create(
            client=client,
            assigned_to=self.employee,
            branch=self.branch,
        )
        JobCardLineItem.objects.create(
            job_card=job_card, service_type=percentage_service,
            negotiated_price=Decimal('200000'), status='handled_paid',
        )
        JobCardLineItem.objects.create(
            job_card=job_card, service_type=percentage_service,
            negotiated_price=Decimal('500000'), status='handled_not_paid',
        )
        JobCardLineItem.objects.create(
            job_card=job_card, service_type=fixed_service,
            negotiated_price=Decimal('100000'), status='handled_paid',
        )
        JobCardLineItem.objects.create(
            job_card=job_card, service_type=excluded_service,
            negotiated_price=Decimal('80000'), status='handled_paid',
        )
        EmployeeServiceCommissionRate.objects.create(
            employee=self.employee, branch=self.branch,
            service_type=percentage_service, rate_mode='percentage',
            rate=Decimal('10'), is_active=True,
        )
        EmployeeServiceCommissionRate.objects.create(
            employee=self.employee, branch=self.branch,
            service_type=fixed_service, rate_mode='fixed',
            rate=Decimal('5000'), is_active=True,
        )
        EmployeeServiceCommissionRate.objects.create(
            employee=self.employee, branch=self.branch,
            service_type=excluded_service, rate_mode='percentage',
            rate=Decimal('0'), is_active=False,
        )

        payable = employee_payable_amount(
            self.employee, self.branch, date.today(), 'commission',
            job_card=job_card,
        )
        self.assertEqual(payable, Decimal('25000.00'))
        self.client.force_login(self.manager)
        payable_response = self.client.get(
            reverse('expenses:employee_payable'),
            {
                'employee': self.employee.pk,
                'type': 'commission',
                'date': date.today().isoformat(),
                'branch': self.branch.pk,
                'job_card': job_card.pk,
            },
        )
        self.assertEqual(payable_response.status_code, 200)
        self.assertEqual(payable_response.json()['amount'], '25000.00')
        commission_form_data = self._expense_data(
            compensation_type='commission',
            job_card=job_card.pk,
            amount='25000',
        )
        commission_form = ExpenseForm(
            data=commission_form_data,
            user=self.manager,
            branch=self.branch,
        )
        self.assertIn(
            job_card, commission_form.fields['job_card'].queryset,
        )
        self.assertEqual(
            commission_form.fields['job_card'].clean(job_card.pk), job_card,
        )
        self.assertTrue(commission_form.is_valid(), commission_form.errors)
        excess_form = ExpenseForm(
            data=dict(commission_form_data, amount='25001'),
            user=self.manager,
            branch=self.branch,
        )
        self.assertFalse(excess_form.is_valid())
        self.assertIn('amount', excess_form.errors)

        Expense.objects.create(
            expense_date=date.today(), description='Partial commission',
            amount=Decimal('10000'), employee=self.employee,
            compensation_type='commission', job_card=job_card,
            paid_by=self.manager, created_by=self.manager, branch=self.branch,
            status='submitted',
        )
        BranchDailyTransaction.objects.create(
            branch=self.branch, business_date=date.today(),
            direction='outflow', category='operating_expense',
            description='Another partial commission', account='cash',
            amount=Decimal('5000'), employee=self.employee,
            compensation_type='commission', job_card=job_card,
            entered_by=self.manager,
        )

        self.assertEqual(
            employee_payable_amount(
                self.employee, self.branch, date.today(), 'commission',
                job_card=job_card,
            ),
            Decimal('10000.00'),
        )
        self.client.force_login(self.manager)
        report = self.client.get(
            reverse('expenses:salary'),
            {'employee': self.employee.pk},
        )
        self.assertEqual(report.context['commission_total'], Decimal('15000'))

    def test_commission_requires_configured_rate_for_each_handled_paid_service(self):
        client = Client.objects.create(
            full_name='Unconfigured Commission Client',
            phone_primary='0700000001',
            branch=self.branch,
        )
        service = ServiceType.objects.create(
            name='Unconfigured Commission Service',
            category='miscellaneous',
        )
        job_card = JobCard.objects.create(
            client=client, assigned_to=self.employee, branch=self.branch,
        )
        JobCardLineItem.objects.create(
            job_card=job_card, service_type=service,
            negotiated_price=Decimal('100000'), status='handled_paid',
        )

        with self.assertRaisesMessage(ValueError, 'No commission rate is configured'):
            employee_payable_amount(
                self.employee, self.branch, date.today(), 'commission',
                job_card=job_card,
            )


class ExistingEmployeePayMigrationTests(TestCase):
    def test_existing_employee_terms_are_copied_to_their_current_branch(self):
        company = Company.objects.create(
            name='Legacy Pay Company', slug='legacy-pay-company',
        )
        branch = Branch.objects.create(company=company, name='TAXMAN')
        employee = User.objects.create_user(
            username='legacy-pay-employee',
            password='pass1234',
            company=company,
            branch=branch,
        )
        EmployeeCompensation.objects.create(
            employee=employee,
            salary_mode='percentage',
            salary_amount=Decimal('300000'),
            salary_percentage=Decimal('15.5'),
            percentage_basis='total_inflow',
            allowance_amount=Decimal('25000'),
        )

        migration = import_module(
            'expenses.migrations.0009_employeebranchpayterms_employeeservicecommissionrate_and_more',
        )
        migration.copy_existing_terms_to_employee_branches(
            apps, SimpleNamespace(connection=connection),
        )

        terms = EmployeeBranchPayTerms.objects.get(
            employee=employee, branch=branch,
        )
        self.assertEqual(terms.salary_mode, 'percentage')
        self.assertEqual(terms.salary_amount, Decimal('300000'))
        self.assertEqual(terms.salary_percentage, Decimal('15.5'))
        self.assertEqual(terms.percentage_basis, 'total_inflow')
        self.assertEqual(terms.allowance_amount, Decimal('25000'))

    def test_configures_existing_employee_pay_and_branch_assignments(self):
        company = Company.objects.create(
            name='TAXMAN', slug='existing-payroll-company',
        )
        aba = Branch.objects.create(company=company, name='ABA UGANDA')
        taxman = Branch.objects.create(company=company, name='TAXMAN')
        prime_focus = Branch.objects.create(
            company=company, name='PRIME FOCUS', external_reporting=True,
        )
        doreen = User.objects.create_user(
            username='doreen', password='pass1234', branch=aba,
            first_name='DOREEN',
        )
        joy = User.objects.create_user(
            username='joy', password='pass1234', company=company,
            first_name='JOY', last_name='KOM',
        )

        migration = import_module(
            'expenses.migrations.0008_configure_existing_employee_pay',
        )
        migration.configure_existing_employee_pay(
            apps, SimpleNamespace(connection=connection),
        )

        doreen.refresh_from_db()
        joy.refresh_from_db()
        doreen_pay = EmployeeCompensation.objects.get(employee=doreen)
        joy_pay = EmployeeCompensation.objects.get(employee=joy)
        self.assertEqual((doreen.company, doreen.branch), (company, taxman))
        self.assertEqual((joy.company, joy.branch), (company, prime_focus))
        self.assertEqual(doreen_pay.salary_mode, 'standard')
        self.assertEqual(doreen_pay.salary_amount, Decimal('500000.00'))
        self.assertEqual(joy_pay.salary_mode, 'percentage')
        self.assertEqual(joy_pay.salary_percentage, Decimal('31.25'))
        self.assertEqual(joy_pay.percentage_basis, 'total_inflow')

    def test_follow_up_migration_seeds_pay_profiles_and_both_expense_forms(self):
        company = Company.objects.create(
            name='Seeded Payroll Co', slug='seeded-payroll-co',
        )
        taxman = Branch.objects.create(company=company, name='TAXMAN')
        prime_focus = Branch.objects.create(
            company=company, name='PRIME FOCUS', external_reporting=True,
        )
        doreen = User.objects.create_user(
            username='asasiira.doreen',
            password='pass1234',
            first_name='ASASIIRA',
            last_name='DOREEN',
            company=company,
            branch=taxman,
        )
        joy = User.objects.create_user(
            username='joy_employee',
            password='pass1234',
            first_name='JOY',
            last_name='EMPLOYEE',
            company=company,
            branch=prime_focus,
        )
        manager = User.objects.create_user(
            username='seeded-payroll-manager',
            password='pass1234',
            role='ceo',
            company=company,
            branch=taxman,
        )

        migration = import_module(
            'expenses.migrations.0010_seed_existing_employee_pay_profiles',
        )
        migration.seed_existing_employee_pay_profiles(
            apps, SimpleNamespace(connection=connection),
        )

        doreen_terms = EmployeeBranchPayTerms.objects.get(
            employee=doreen, branch=taxman,
        )
        joy_terms = EmployeeBranchPayTerms.objects.get(
            employee=joy, branch=prime_focus,
        )
        self.assertEqual(doreen_terms.salary_mode, 'standard')
        self.assertEqual(doreen_terms.salary_amount, Decimal('500000.00'))
        self.assertEqual(joy_terms.salary_mode, 'percentage')
        self.assertEqual(joy_terms.salary_percentage, Decimal('31.25'))
        self.assertEqual(joy_terms.percentage_basis, 'total_inflow')

        expense_form = ExpenseForm(user=manager, branch=taxman)
        expense_employees = dict(
            expense_form.fields['category'].choices,
        )['Employees']
        self.assertIn(f'employee:{doreen.pk}', [
            value for value, label in expense_employees
        ])

        daily_form = BranchDailyTransactionForm(
            branches=Branch.objects.filter(pk=prime_focus.pk),
            initial={'branch': prime_focus.pk},
            expense_only=True,
            user=manager,
        )
        daily_employees = dict(
            daily_form.fields['expense_category'].choices,
        )['Employees']
        self.assertIn(f'employee:{joy.pk}', [
            value for value, label in daily_employees
        ])

        doreen_terms.salary_amount = Decimal('600000.00')
        doreen_terms.save(update_fields=['salary_amount'])
        migration.seed_existing_employee_pay_profiles(
            apps, SimpleNamespace(connection=connection),
        )
        doreen_terms.refresh_from_db()
        self.assertEqual(doreen_terms.salary_amount, Decimal('600000.00'))


class CreditExpenseSettlementTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(
            name='Credit Expense Co', slug='credit-expense-co',
        )
        self.branch = Branch.objects.create(
            company=self.company, name='TAXMAN',
        )
        self.manager = User.objects.create_user(
            username='credit-expense-manager',
            password='pass1234',
            role='manager',
            company=self.company,
            branch=self.branch,
        )
        self.category = ExpenseCategory.objects.create(
            name='Office supplies', approval_required=True,
        )
        self.client.force_login(self.manager)

    def test_vendor_report_shows_balances_and_date_filtered_running_statement(self):
        today = timezone.localdate()
        earlier = today - timezone.timedelta(days=2)
        acme_expense = Expense.objects.create(
            expense_date=earlier,
            branch=self.branch,
            category=self.category,
            description='Paper order',
            amount=Decimal('100000'),
            supplier='Acme Supplies',
            payment_method='credit',
            status='approved',
            created_by=self.manager,
        )
        Expense.objects.create(
            expense_date=earlier,
            branch=self.branch,
            category=self.category,
            description='Cleaning order',
            amount=Decimal('50000'),
            supplier='Office Mart',
            payment_method='credit',
            status='approved',
            created_by=self.manager,
        )
        ExpenseCreditPayment.objects.create(
            expense=acme_expense,
            payment_date=today,
            amount=Decimal('30000'),
            payment_method='cash',
            reference='ACME-PAY-001',
            recorded_by=self.manager,
        )

        response = self.client.get(reverse('expenses:vendor_report'), {
            'vendor': 'Acme Supplies',
            'start_date': today.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_credit'], Decimal('150000'))
        self.assertEqual(response.context['total_paid'], Decimal('30000'))
        self.assertEqual(response.context['total_outstanding'], Decimal('120000'))
        self.assertEqual(response.context['selected_summary']['outstanding'], Decimal('70000'))
        self.assertEqual(response.context['opening_balance'], Decimal('100000'))
        self.assertEqual(response.context['closing_balance'], Decimal('70000'))
        self.assertEqual(len(response.context['transactions']), 1)
        payment = response.context['transactions'][0]
        self.assertEqual(payment['type'], 'Supplier payment')
        self.assertEqual(payment['reference'], 'ACME-PAY-001')
        self.assertEqual(payment['balance'], Decimal('70000'))
        self.assertContains(response, 'Acme Supplies')
        self.assertContains(response, 'Office Mart')

    def test_partial_settlement_caps_payments_and_updates_cash_and_supplier_balance(self):
        today = timezone.localdate()
        expense = Expense.objects.create(
            expense_date=today,
            branch=self.branch,
            category=self.category,
            description='Paper and toner',
            amount=Decimal('100000'),
            supplier='Acme Supplies',
            payment_method='credit',
            status='approved',
            created_by=self.manager,
        )

        list_response = self.client.get(reverse('expenses:list'))
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(list_response.context['credit_balance_total'], Decimal('100000'))

        settlement_url = reverse('expenses:credit_settle', args=[expense.pk])
        first_payment = self.client.post(settlement_url, {
            'payment_date': today.isoformat(),
            'amount': '40000',
            'payment_method': 'cash',
            'reference': 'ACME-001',
        })
        self.assertEqual(first_payment.status_code, 302)
        self.assertEqual(
            ExpenseCreditPayment.objects.filter(expense=expense).aggregate(
                total=Sum('amount'),
            )['total'],
            Decimal('40000'),
        )
        cash_summary = branch_cash_summary(self.branch, today, today)
        self.assertEqual(cash_summary['outflow'], Decimal('40000'))

        list_response = self.client.get(reverse('expenses:list'))
        self.assertEqual(list_response.context['credit_balance_total'], Decimal('60000'))
        self.assertContains(list_response, 'Acme Supplies')

        overpayment = self.client.post(settlement_url, {
            'payment_date': today.isoformat(),
            'amount': '60001',
            'payment_method': 'bank_transfer',
            'reference': 'ACME-002',
        })
        self.assertEqual(overpayment.status_code, 200)
        self.assertContains(overpayment, 'Payment cannot exceed the remaining balance')
        self.assertEqual(
            ExpenseCreditPayment.objects.filter(expense=expense).count(), 1,
        )

        final_payment = self.client.post(settlement_url, {
            'payment_date': today.isoformat(),
            'amount': '60000',
            'payment_method': 'bank_transfer',
            'reference': 'ACME-003',
        })
        self.assertEqual(final_payment.status_code, 302)
        self.assertEqual(
            branch_cash_summary(self.branch, today, today)['outflow'],
            Decimal('100000'),
        )
        list_response = self.client.get(reverse('expenses:list'))
        self.assertEqual(list_response.context['credit_balance_total'], Decimal('0'))

    def test_credit_expense_requires_a_supplier(self):
        response = self.client.post(reverse('expenses:create'), {
            'expense_date': timezone.localdate().isoformat(),
            'category': f'category:{self.category.pk}',
            'description': 'Unidentified supplier purchase',
            'amount': '25000',
            'payment_method': 'credit',
            'supplier': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter the supplier for a credit expense.')
        self.assertFalse(Expense.objects.filter(payment_method='credit').exists())

    def test_payroll_counts_credit_compensation_only_when_settled(self):
        employee = User.objects.create_user(
            username='credit-payroll-employee',
            password='pass1234',
            role='tax_officer',
            company=self.company,
            branch=self.branch,
        )
        EmployeeCompensation.objects.create(
            employee=employee,
            salary_mode='standard',
            salary_amount=Decimal('100000'),
        )
        expense = Expense.objects.create(
            expense_date=timezone.localdate(),
            branch=self.branch,
            description='Salary payable',
            amount=Decimal('40000'),
            supplier='Credit payroll',
            employee=employee,
            compensation_type='salary',
            payment_method='credit',
            status='approved',
            created_by=self.manager,
        )

        report = self.client.get(reverse('expenses:salary'))
        estimate = next(
            item for item in report.context['pay_estimates']
            if item['employee'] == employee
        )
        self.assertEqual(estimate['salary_recorded'], Decimal('0'))

        self.client.post(reverse('expenses:credit_settle', args=[expense.pk]), {
            'payment_date': timezone.localdate().isoformat(),
            'amount': '20000',
            'payment_method': 'cash',
            'reference': 'PAYROLL-CREDIT-01',
        })
        report = self.client.get(reverse('expenses:salary'))
        estimate = next(
            item for item in report.context['pay_estimates']
            if item['employee'] == employee
        )
        self.assertEqual(estimate['salary_recorded'], Decimal('20000'))
