from datetime import date
from decimal import Decimal

from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from billing.models import (
    BranchDailySummary, BranchDailyTransaction, Invoice, OtherIncome, Payment,
)
from clients.models import Client
from core.models import AuditLog, Branch, Company, User
from core.branch_reporting import branch_cash_summary
from expenses.models import (
    EmployeeBranchPayTerms, EmployeeCompensation,
    EmployeeServiceCommissionRate, Expense, ExpenseCategory,
    ExpenseCreditPayment,
)
from documents.forms import BranchDailySummaryForm
from documents.models import BranchAccountTransfer, BranchBalanceSheetEntry
from services.models import JobCard, JobCardLineItem, ServiceType


class DocumentReportsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='reporttester',
            password='pass1234',
            role='admin',
        )
        self.client.force_login(self.user)
        self.client_obj = Client.objects.create(
            full_name='Reporting Client',
            phone_primary='+256700000010',
            created_by=self.user,
        )

    def test_monthly_report_uses_payment_date_for_collections(self):
        # Use a far-future month to avoid polluted test database values.
        invoice_old = Invoice.objects.create(
            client=self.client_obj,
            due_date=date(2099, 3, 1),
            subtotal=Decimal('1000'),
            vat_total=Decimal('0'),
            grand_total=Decimal('1000'),
            date_issued=date(2099, 1, 10),
            status='sent',
            created_by=self.user,
        )
        pay_old = Payment.objects.create(
            invoice=invoice_old,
            amount=Decimal('500'),
            received_by=self.user,
        )
        Payment.objects.filter(pk=pay_old.pk).update(payment_date=date(2099, 2, 10))

        invoice_current = Invoice.objects.create(
            client=self.client_obj,
            due_date=date(2099, 3, 1),
            subtotal=Decimal('2000'),
            vat_total=Decimal('0'),
            grand_total=Decimal('2000'),
            status='sent',
            created_by=self.user,
        )
        Invoice.objects.filter(pk=invoice_current.pk).update(date_issued=date(2099, 2, 5))
        invoice_current.refresh_from_db()
        pay_current = Payment.objects.create(
            invoice=invoice_current,
            amount=Decimal('2500'),
            received_by=self.user,
        )
        Payment.objects.filter(pk=pay_current.pk).update(payment_date=date(2099, 2, 15))

        response = self.client.get(reverse('documents:monthly_report'), {
            'month': '2',
            'year': '2099',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_invoiced'], Decimal('2000'))
        self.assertEqual(response.context['total_collected'], Decimal('3000'))

    def test_audit_books_uses_payment_date_for_yearly_collections(self):
        invoice_current = Invoice.objects.create(
            client=self.client_obj,
            due_date=date(2025, 3, 1),
            subtotal=Decimal('2000'),
            vat_total=Decimal('0'),
            grand_total=Decimal('2000'),
            status='sent',
            created_by=self.user,
        )
        Invoice.objects.filter(pk=invoice_current.pk).update(date_issued=date(2025, 2, 5))
        invoice_current.refresh_from_db()

        invoice_old = Invoice.objects.create(
            client=self.client_obj,
            due_date=date(2024, 2, 1),
            subtotal=Decimal('1000'),
            vat_total=Decimal('0'),
            grand_total=Decimal('1000'),
            status='sent',
            created_by=self.user,
        )
        Invoice.objects.filter(pk=invoice_old.pk).update(date_issued=date(2024, 1, 10))
        invoice_old.refresh_from_db()

        pay_current = Payment.objects.create(
            invoice=invoice_current,
            amount=Decimal('2000'),
            received_by=self.user,
        )
        Payment.objects.filter(pk=pay_current.pk).update(payment_date=date(2025, 2, 15))

        pay_old = Payment.objects.create(
            invoice=invoice_old,
            amount=Decimal('500'),
            received_by=self.user,
        )
        Payment.objects.filter(pk=pay_old.pk).update(payment_date=date(2025, 2, 18))

        response = self.client.get(reverse('documents:audit_books'), {
            'year': '2025',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_revenue'], Decimal('2000'))
        self.assertEqual(response.context['total_collected'], Decimal('2500'))

    def test_financial_reports_reconcile_cash_and_show_receivables(self):
        Payment.objects.create(
            client=self.client_obj,
            amount=Decimal('1000'),
            payment_date=date(2099, 1, 15),
            received_by=self.user,
        )
        OtherIncome.objects.create(
            source_name='Opening period grant',
            amount=Decimal('100'),
            income_date=date(2099, 1, 20),
            recorded_by=self.user,
        )
        Expense.objects.create(
            expense_date=date(2099, 1, 25),
            description='Prior period expense',
            amount=Decimal('50'),
            status='approved',
            paid_by=self.user,
            created_by=self.user,
            approved_by=self.user,
        )

        invoice = Invoice.objects.create(
            client=self.client_obj,
            due_date=date(2099, 3, 1),
            subtotal=Decimal('1000'),
            vat_total=Decimal('0'),
            grand_total=Decimal('1000'),
            status='sent',
            created_by=self.user,
        )
        Invoice.objects.filter(pk=invoice.pk).update(date_issued=date(2099, 2, 5))
        invoice.refresh_from_db()
        Payment.objects.create(
            invoice=invoice,
            amount=Decimal('300'),
            payment_date=date(2099, 2, 15),
            received_by=self.user,
        )
        OtherIncome.objects.create(
            source_name='Current period interest',
            amount=Decimal('70'),
            income_date=date(2099, 2, 18),
            recorded_by=self.user,
        )
        Expense.objects.create(
            expense_date=date(2099, 2, 20),
            description='Current period expense',
            amount=Decimal('125'),
            status='approved',
            paid_by=self.user,
            created_by=self.user,
            approved_by=self.user,
        )
        Expense.objects.create(
            expense_date=date(2099, 2, 22),
            description='Pending expense',
            amount=Decimal('500'),
            status='submitted',
            paid_by=self.user,
            created_by=self.user,
        )

        response = self.client.get(reverse('documents:financial_reports'), {
            'from': '2099-02-01',
            'to': '2099-02-28',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['opening_cash'], Decimal('1050'))
        self.assertEqual(response.context['customer_receipts'], Decimal('300'))
        self.assertEqual(response.context['other_receipts'], Decimal('70'))
        self.assertEqual(response.context['cash_outflow'], Decimal('125'))
        self.assertEqual(response.context['net_cash_flow'], Decimal('245'))
        self.assertEqual(response.context['closing_cash'], Decimal('1295'))
        self.assertEqual(response.context['accounts_receivable'], Decimal('700'))
        self.assertEqual(response.context['tracked_assets'], Decimal('1995'))
        self.assertEqual(response.context['transactions'].paginator.count, 3)
        self.assertContains(response, 'Cash Flow Statement')
        self.assertNotContains(response, 'Balance Sheet Snapshot')
        self.assertContains(response, reverse('documents:balance_sheet_report'))

    def test_cash_flow_and_balance_sheet_are_separate_reports(self):
        cash_flow = self.client.get(reverse('documents:financial_reports'), {
            'period': 'this_week',
        })
        balance_sheet = self.client.get(reverse('documents:balance_sheet_report'), {
            'period': 'this_week',
        })

        self.assertEqual(cash_flow.status_code, 200)
        self.assertEqual(balance_sheet.status_code, 200)
        self.assertEqual(balance_sheet.context['report_view'], 'balance_sheet')
        self.assertContains(cash_flow, 'Cash Accountability')
        self.assertNotContains(cash_flow, 'Balance Sheet Snapshot')
        self.assertContains(balance_sheet, 'Balance Sheet Snapshot')
        self.assertContains(balance_sheet, 'Total tracked assets')
        self.assertNotContains(balance_sheet, 'Cash Accountability')

    def test_financial_reports_reject_reversed_date_range(self):
        response = self.client.get(reverse('documents:financial_reports'), {
            'from': '2099-02-28',
            'to': '2099-02-01',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'The start date must be on or before the end date.')

    def test_capital_injections_and_drawings_are_separate_from_operating_profit(self):
        company = Company.objects.create(name='Capital Report Co', slug='capital-report')
        internal_branch = Branch.objects.create(company=company, name='TAXMAN')
        external_branch = Branch.objects.create(
            company=company, name='ABA UGANDA', external_reporting=True,
        )
        self.user.company = company
        self.user.branch = internal_branch
        self.user.save(update_fields=['company', 'branch'])
        today = timezone.localdate()
        drawing_category, _ = ExpenseCategory.objects.get_or_create(name='Drawing')
        OtherIncome.objects.create(
            source_name='Capital injection', category='capital_injection',
            amount=Decimal('1000'), income_date=today,
            recorded_by=self.user, branch=internal_branch,
        )
        Expense.objects.create(
            expense_date=today, category=drawing_category,
            description='Owner withdrawal', amount=Decimal('200'),
            status='approved', paid_by=self.user, created_by=self.user,
            approved_by=self.user, branch=internal_branch,
        )
        for branch, direction, category, amount in (
            (external_branch, 'inflow', 'capital_injection', '500'),
            (external_branch, 'outflow', 'drawing', '50'),
        ):
            BranchDailyTransaction.objects.create(
                branch=branch, business_date=today, direction=direction,
                category=category, description='Capital activity',
                amount=Decimal(amount), entered_by=self.user,
            )

        response = self.client.get(reverse('documents:financial_reports'), {
            'period': 'this_month',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['capital_injection_total'], Decimal('1500'))
        self.assertEqual(response.context['drawing_total'], Decimal('250'))
        self.assertEqual(response.context['capital_net_total'], Decimal('1250'))
        self.assertEqual(response.context['cash_inflow'], Decimal('1500'))
        self.assertEqual(response.context['cash_outflow'], Decimal('250'))
        comparison = {
            row['branch'].pk: row for row in response.context['branch_comparison']
        }
        self.assertEqual(comparison[internal_branch.pk]['operating_inflow'], Decimal('0'))
        self.assertEqual(comparison[internal_branch.pk]['operating_profit'], Decimal('0'))
        self.assertEqual(comparison[external_branch.pk]['operating_inflow'], Decimal('0'))
        self.assertEqual(comparison[external_branch.pk]['operating_profit'], Decimal('0'))

        injection_rows = self.client.get(
            reverse('documents:financial_reports'),
            {'period': 'this_month', 'record_type': 'capital_injection'},
        )
        drawing_rows = self.client.get(
            reverse('documents:financial_reports'),
            {'period': 'this_month', 'record_type': 'drawing'},
        )
        self.assertEqual(len(list(injection_rows.context['transactions'])), 2)
        self.assertEqual(len(list(drawing_rows.context['transactions'])), 2)

    def test_financial_report_filters_service_category_method_and_record_type(self):
        today = timezone.localdate()
        filing_service = ServiceType.objects.create(
            name='URA Filing Report Test', category='ura_filing',
        )
        advisory_service = ServiceType.objects.create(
            name='Advisory Report Test', category='advisory',
        )
        Payment.objects.create(
            client=self.client_obj, service_type=filing_service,
            amount=Decimal('100'), payment_date=today, received_by=self.user,
        )
        Payment.objects.create(
            client=self.client_obj, service_type=advisory_service,
            amount=Decimal('75'), payment_date=today, received_by=self.user,
        )
        Payment.objects.create(
            client=self.client_obj, amount=Decimal('20'),
            payment_date=today, received_by=self.user,
        )
        category = ExpenseCategory.objects.create(name='Report Filter Expense')
        Expense.objects.create(
            expense_date=today, category=category, description='Filtered expense',
            amount=Decimal('30'), payment_method='mobile_money',
            status='approved', paid_by=self.user, created_by=self.user,
            approved_by=self.user,
        )
        Expense.objects.create(
            expense_date=today, description='Uncategorized expense',
            amount=Decimal('10'), payment_method='cash',
            status='approved', paid_by=self.user, created_by=self.user,
            approved_by=self.user,
        )

        service_response = self.client.get(reverse('documents:financial_reports'), {
            'period': 'this_week',
            'service': filing_service.pk,
        })

        self.assertEqual(service_response.status_code, 200)
        self.assertEqual(service_response.context['period'], 'this_week')
        self.assertEqual(
            service_response.context['date_from'],
            today - timezone.timedelta(days=today.weekday()),
        )
        self.assertEqual(service_response.context['date_to'], today)
        self.assertEqual(
            service_response.context['period_options'],
            [('this_week', 'This week'), ('this_month', 'This month')],
        )
        self.assertEqual(service_response.context['cash_inflow'], Decimal('195'))
        self.assertEqual(service_response.context['cash_outflow'], Decimal('40'))
        service_rows = list(service_response.context['transactions'])
        self.assertEqual(len(service_rows), 1)
        self.assertEqual(service_rows[0]['service_names'], [filing_service.name])
        self.assertContains(
            service_response,
            '<label class="form-label" for="report-period">Reporting period</label>',
        )

        expense_response = self.client.get(reverse('documents:financial_reports'), {
            'period': 'this_week',
            'category': f'expense:{category.pk}',
            'record_type': 'expense',
            'method': 'mobile_money',
        })

        self.assertEqual(expense_response.status_code, 200)
        self.assertEqual(expense_response.context['cash_inflow'], Decimal('195'))
        self.assertEqual(expense_response.context['cash_outflow'], Decimal('40'))
        expense_rows = list(expense_response.context['transactions'])
        self.assertEqual(len(expense_rows), 1)
        self.assertEqual(expense_rows[0]['type_key'], 'expense')
        self.assertEqual(expense_rows[0]['outflow'], Decimal('30'))

        uncategorized_payment_response = self.client.get(
            reverse('documents:financial_reports'),
            {'period': 'this_week', 'category': 'payment:uncategorized'},
        )
        uncategorized_expense_response = self.client.get(
            reverse('documents:financial_reports'),
            {'period': 'this_week', 'category': 'expense:uncategorized'},
        )

        self.assertEqual(
            len(list(uncategorized_payment_response.context['transactions'])), 1,
        )
        self.assertEqual(
            list(uncategorized_payment_response.context['transactions'])[0]['type_key'],
            'payment',
        )
        self.assertEqual(
            len(list(uncategorized_expense_response.context['transactions'])), 1,
        )
        self.assertEqual(
            list(uncategorized_expense_response.context['transactions'])[0]['type_key'],
            'expense',
        )

    def test_financial_report_pagination_preserves_active_filters(self):
        today = timezone.localdate()
        service = ServiceType.objects.create(
            name='Pagination Report Test', category='ura_filing',
        )
        Payment.objects.bulk_create([
            Payment(
                client=self.client_obj, service_type=service,
                amount=Decimal('1'), payment_date=today, received_by=self.user,
            )
            for _ in range(51)
        ])

        response = self.client.get(reverse('documents:financial_reports'), {
            'period': 'this_week',
            'service': service.pk,
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['transactions'].has_next())
        self.assertEqual(
            response.context['filter_query'],
            f'period=this_week&service={service.pk}',
        )


class ExternalBranchReportTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='Branch Report Co', slug='branch-report')
        self.branch = Branch.objects.create(
            company=self.company, name='PRIME FOCUS', external_reporting=True,
        )
        self.other_branch = Branch.objects.create(
            company=self.company, name='ABA UGANDA', external_reporting=True,
        )
        self.manager = User.objects.create_user(
            username='prime_manager', password='pass1234', role='manager',
            company=self.company, branch=self.branch,
        )
        self.client.force_login(self.manager)
        BranchDailySummary.objects.create(
            branch=self.branch, business_date=date(2099, 1, 3),
            opening_balance=Decimal('800'), cash_inflow=Decimal('100'),
            cash_outflow=Decimal('50'), closing_balance=Decimal('850'),
            submitted_by=self.manager,
        )
        BranchDailySummary.objects.create(
            branch=self.branch, business_date=date(2099, 1, 4),
            opening_balance=Decimal('850'), cash_inflow=Decimal('200'),
            cash_outflow=Decimal('30'), closing_balance=Decimal('1020'),
            submitted_by=self.manager,
        )
        BranchDailySummary.objects.create(
            branch=self.other_branch, business_date=date(2099, 1, 4),
            opening_balance=Decimal('0'), cash_inflow=Decimal('999'),
            cash_outflow=Decimal('0'), closing_balance=Decimal('999'),
            submitted_by=self.manager,
        )

    def test_external_credit_expense_records_cash_only_when_settled(self):
        today = timezone.localdate()
        category = ExpenseCategory.objects.create(
            name='External supplies', approval_required=True,
        )
        response = self.client.post(
            reverse('documents:branch_daily_expense'),
            {
                'branch': self.branch.pk,
                'business_date': today.isoformat(),
                'direction': 'outflow',
                'category': 'operating_expense',
                'expense_category': f'category:{category.pk}',
                'description': 'Printer paper',
                'payment_method': 'credit',
                'supplier': 'Paper House',
                'amount': '50000',
                'reference': 'PAPER-CREDIT-01',
            },
        )

        self.assertEqual(response.status_code, 302)
        expense = Expense.objects.get(reference='PAPER-CREDIT-01')
        self.assertEqual(expense.status, 'submitted')
        self.assertEqual(expense.supplier, 'Paper House')
        self.assertFalse(BranchDailyTransaction.objects.exists())

        self.client.post(reverse('expenses:approve', args=[expense.pk]))
        payment_response = self.client.post(
            reverse('expenses:credit_settle', args=[expense.pk]),
            {
                'payment_date': today.isoformat(),
                'amount': '20000',
                'payment_method': 'mobile_money',
                'reference': 'PAPER-PAYMENT-01',
            },
        )

        self.assertEqual(payment_response.status_code, 302)
        self.assertEqual(
            ExpenseCreditPayment.objects.filter(expense=expense).aggregate(
                total=Sum('amount'),
            )['total'],
            Decimal('20000'),
        )
        ledger_entry = BranchDailyTransaction.objects.get(
            reference='PAPER-PAYMENT-01',
        )
        self.assertEqual(ledger_entry.direction, 'outflow')
        self.assertEqual(ledger_entry.amount, Decimal('20000'))
        self.assertEqual(
            branch_cash_summary(self.branch, today, today)['outflow'],
            Decimal('20000'),
        )

    def test_external_daily_summaries_roll_up_for_assigned_branch_only(self):
        response = self.client.get(reverse('documents:financial_reports'), {
            'from': '2099-01-03',
            'to': '2099-01-04',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['cash_inflow'], Decimal('300'))
        self.assertEqual(response.context['cash_outflow'], Decimal('80'))
        self.assertEqual(response.context['opening_cash'], Decimal('800'))
        self.assertEqual(response.context['closing_cash'], Decimal('1020'))
        self.assertEqual(
            [row['branch'].pk for row in response.context['branch_comparison']],
            [self.branch.pk],
        )
        self.assertEqual(response.context['selected_branch'], self.branch)
        self.assertEqual(response.context['transactions'].paginator.count, 2)

    def test_daily_summary_form_defaults_to_users_only_external_branch(self):
        form = BranchDailySummaryForm(
            branches=Branch.objects.filter(pk=self.branch.pk),
        )

        self.assertEqual(form['branch'].value(), self.branch.pk)

    def test_daily_entry_form_opens_as_modal_from_branch_page(self):
        response = self.client.get(reverse('documents:branch_daily_summaries'))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['open_summary_modal'])
        self.assertEqual(response.context['form']['branch'].value(), self.branch.pk)
        self.assertContains(response, 'id="branchEntryModal"')
        self.assertContains(response, 'Branch reports')
        self.assertContains(response, 'Transaction ledger')
        self.assertContains(response, 'Bank deposit')
        response = self.client.get(
            reverse('documents:branch_daily_summaries'),
            {'open': 'summary'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['open_summary_modal'])
        self.assertContains(response, 'class="modal-overlay open"')
        self.assertContains(response, "searchParams.delete('open')")

    def test_employee_pay_can_be_recorded_from_daily_transaction_category(self):
        employee = User.objects.create_user(
            username='prime_employee', password='pass1234',
            role='tax_officer', company=self.company, branch=self.branch,
            first_name='Prime', last_name='Employee',
        )
        EmployeeCompensation.objects.create(
            employee=employee,
            salary_amount=Decimal('300000'),
            allowance_amount=Decimal('50000'),
        )
        ledger_url = reverse('documents:branch_daily_ledger')
        page = self.client.get(ledger_url, {
            'branch': self.branch.pk,
            'open': 'transaction',
        })

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f'value="employee:{employee.pk}"')
        response = self.client.post(ledger_url, {
            'branch': self.branch.pk,
            'business_date': timezone.localdate().isoformat(),
            'direction': 'outflow',
            'category': f'employee:{employee.pk}',
            'employee': employee.pk,
            'compensation_type': 'allowance',
            'description': 'Employee allowance',
            'account': 'cash',
            'amount': '50000',
            'reference': '',
            'period': 'today',
        })

        self.assertEqual(response.status_code, 302)
        entry = BranchDailyTransaction.objects.get(description='Employee allowance')
        self.assertEqual(entry.employee, employee)
        self.assertEqual(entry.category, 'operating_expense')
        self.assertIsNone(entry.expense_category)
        self.assertEqual(entry.compensation_type, 'allowance')

        expense_url = reverse('documents:branch_daily_expense')
        expense_page = self.client.get(expense_url, {
            'branch': self.branch.pk,
            'open': 'transaction',
        })
        self.assertEqual(expense_page.status_code, 200)
        self.assertContains(expense_page, f'value="employee:{employee.pk}"')
        expense_response = self.client.post(expense_url, {
            'branch': self.branch.pk,
            'business_date': timezone.localdate().isoformat(),
            'direction': 'outflow',
            'category': 'operating_expense',
            'expense_category': f'employee:{employee.pk}',
            'employee': employee.pk,
            'compensation_type': 'salary',
            'description': 'Employee salary',
            'account': 'cash',
            'amount': '300000',
            'reference': '',
            'period': 'today',
        })

        self.assertEqual(expense_response.status_code, 302)
        salary_entry = BranchDailyTransaction.objects.get(
            description='Employee salary',
        )
        self.assertEqual(salary_entry.employee, employee)
        self.assertEqual(salary_entry.compensation_type, 'salary')

    def test_branch_expense_lists_employee_with_terms_for_selected_branch(self):
        category = ExpenseCategory.objects.create(
            name='Branch Expense Category',
            is_active=True,
        )
        employee = User.objects.create_user(
            username='deployed_employee', password='pass1234',
            role='tax_officer', company=self.company, branch=self.other_branch,
        )
        EmployeeBranchPayTerms.objects.create(
            employee=employee, branch=self.branch,
            salary_amount=Decimal('350000'),
        )

        response = self.client.get(
            reverse('documents:branch_daily_expense'),
            {'branch': self.branch.pk, 'open': 'transaction'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            employee,
            response.context['form'].fields['employee'].queryset,
        )
        self.assertContains(response, f'value="employee:{employee.pk}"')
        self.assertContains(response, f'value="category:{category.pk}"')
        payable = self.client.get(
            reverse('expenses:employee_payable'),
            {
                'employee': employee.pk,
                'type': 'salary',
                'date': timezone.localdate().isoformat(),
                'branch': self.branch.pk,
            },
        )
        self.assertEqual(payable.status_code, 200)
        self.assertEqual(payable.json()['amount'], '350000.00')

    def test_commission_can_be_paid_once_from_external_branch_ledger(self):
        employee = User.objects.create_user(
            username='commission_employee', password='pass1234',
            role='tax_officer', company=self.company, branch=self.branch,
        )
        client = Client.objects.create(
            full_name='Commission Ledger Client',
            phone_primary='0700000010',
            branch=self.branch,
        )
        service = ServiceType.objects.create(
            name='Commission Ledger Service',
            category='miscellaneous',
        )
        job_card = JobCard.objects.create(
            client=client, assigned_to=employee, branch=self.branch,
        )
        JobCardLineItem.objects.create(
            job_card=job_card, service_type=service,
            negotiated_price=Decimal('120000'), status='handled_paid',
        )
        EmployeeServiceCommissionRate.objects.create(
            employee=employee, branch=self.branch, service_type=service,
            rate_mode='percentage', rate=Decimal('10'), is_active=True,
        )
        expense_url = reverse('documents:branch_daily_expense')
        payload = {
            'branch': self.branch.pk,
            'business_date': timezone.localdate().isoformat(),
            'direction': 'outflow',
            'category': 'operating_expense',
            'expense_category': f'employee:{employee.pk}',
            'employee': employee.pk,
            'compensation_type': 'commission',
            'job_card': job_card.pk,
            'description': 'Commission for completed task',
            'account': 'cash',
            'amount': '12000',
            'reference': '',
            'period': 'today',
        }

        response = self.client.post(expense_url, payload)

        self.assertEqual(response.status_code, 302)
        transaction = BranchDailyTransaction.objects.get(
            description='Commission for completed task',
        )
        self.assertEqual(transaction.employee, employee)
        self.assertEqual(transaction.job_card, job_card)
        self.assertEqual(transaction.compensation_type, 'commission')

        duplicate_response = self.client.post(
            expense_url,
            dict(payload, description='Duplicate commission payment'),
        )
        self.assertEqual(duplicate_response.status_code, 200)
        self.assertFalse(
            BranchDailyTransaction.objects.filter(
                description='Duplicate commission payment',
            ).exists(),
        )

    def test_external_daily_summary_prefills_balances_and_ledger_totals(self):
        business_date = timezone.localdate()
        previous_summary_date = business_date - timezone.timedelta(days=2)
        BranchDailySummary.objects.create(
            branch=self.branch, business_date=previous_summary_date,
            opening_balance=Decimal('900'), cash_inflow=Decimal('100'),
            cash_outflow=Decimal('0'), closing_balance=Decimal('1000'),
            submitted_by=self.manager,
        )
        for entry_date, direction, category, amount in (
            (business_date - timezone.timedelta(days=1), 'inflow', 'service_receipt', '300'),
            (business_date - timezone.timedelta(days=1), 'outflow', 'operating_expense', '50'),
            (business_date, 'inflow', 'service_receipt', '150'),
            (business_date, 'outflow', 'operating_expense', '20'),
        ):
            BranchDailyTransaction.objects.create(
                branch=self.branch, business_date=entry_date,
                direction=direction, category=category,
                description='Daily summary prefill test', account='cash',
                amount=Decimal(amount), entered_by=self.manager,
            )

        response = self.client.get(reverse('documents:branch_daily_summaries'), {
            'branch': self.branch.pk,
            'date': business_date.isoformat(),
            'open': 'summary',
        })

        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertEqual(form['opening_balance'].value(), Decimal('1250'))
        self.assertEqual(form['cash_inflow'].value(), Decimal('150'))
        self.assertEqual(form['cash_outflow'].value(), Decimal('20'))
        self.assertEqual(form['closing_balance'].value(), Decimal('1380'))
        self.assertContains(response, 'updateClosingBalance')

    def test_external_opening_balance_includes_ledger_history_without_prior_summary(self):
        business_date = timezone.localdate()
        for direction, category, amount in (
            ('inflow', 'service_receipt', '400'),
            ('outflow', 'operating_expense', '100'),
        ):
            BranchDailyTransaction.objects.create(
                branch=self.branch,
                business_date=business_date - timezone.timedelta(days=1),
                direction=direction, category=category,
                description='Prior ledger balance', account='cash',
                amount=Decimal(amount), entered_by=self.manager,
            )

        response = self.client.get(reverse('documents:branch_daily_summaries'), {
            'branch': self.branch.pk,
            'date': business_date.isoformat(),
            'open': 'summary',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['form']['opening_balance'].value(),
            Decimal('300'),
        )

    def test_invalid_daily_entry_keeps_modal_open(self):
        response = self.client.post(reverse('documents:branch_daily_summaries'), {
            'branch': self.branch.pk,
            'business_date': '2099-01-01',
            'opening_balance': '0',
            'cash_inflow': '0',
            'cash_outflow': '0',
            'closing_balance': '0',
            'notes': '',
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['open_summary_modal'])
        self.assertContains(response, 'A daily summary cannot be dated in the future.')

    def test_manager_ledger_stays_in_workspace_when_other_branch_is_requested(self):
        response = self.client.get(reverse('documents:financial_reports'), {
            'branch': self.other_branch.pk,
        })

        self.assertEqual(response.status_code, 404)
        ledger_response = self.client.get(reverse('documents:branch_daily_ledger'), {
            'branch': self.other_branch.pk,
        })
        self.assertEqual(ledger_response.status_code, 200)
        self.assertEqual(
            ledger_response.context['selected_branch'],
            self.branch,
        )
        self.assertEqual(
            ledger_response.context['transactions'].paginator.count,
            0,
        )

    def test_daily_ledger_records_external_transactions_and_blocks_duplicate_references(self):
        business_date = timezone.localdate()
        url = reverse('documents:branch_daily_ledger')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['form']['branch'].value(), self.branch.pk)
        self.assertContains(response, 'Daily Transaction Ledger')
        self.assertContains(response, 'class="form-control"')
        self.assertContains(response, 'What was received or paid?')
        self.assertContains(response, 'Record money in or out for the selected branch.')
        self.assertContains(response, 'ledgerCategoryDirections')
        ledger_html = response.content.decode()
        filter_card_start = ledger_html.index('<section class="card-box mb-3">')
        filter_card_end = ledger_html.index('</section>', filter_card_start)
        add_transaction_position = ledger_html.index('id="openLedgerEntryModal"')
        self.assertLess(filter_card_start, add_transaction_position)
        self.assertLess(add_transaction_position, filter_card_end)
        self.assertNotIn('page-header-actions', ledger_html)

        payload = {
            'branch': self.branch.pk,
            'business_date': business_date.isoformat(),
            'direction': 'inflow',
            'category': 'service_receipt',
            'description': 'Tax service payment',
            'account': 'cash',
            'amount': '125000',
            'reference': 'PF-1001',
        }
        response = self.client.post(url, payload)
        self.assertRedirects(
            response,
            f'{url}?branch={self.branch.pk}&date={business_date.isoformat()}',
        )
        self.assertEqual(BranchDailyTransaction.objects.count(), 1)

        response = self.client.post(url, payload)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors)
        self.assertEqual(BranchDailyTransaction.objects.count(), 1)

    def test_expense_shortcut_prefills_external_branch_outflow(self):
        response = self.client.get(reverse('documents:branch_daily_expense'), {
            'branch': self.branch.pk,
            'open': 'transaction',
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['open_transaction_modal'])
        self.assertTrue(response.context['expense_only'])
        self.assertEqual(response.context['form']['branch'].value(), self.branch.pk)
        self.assertEqual(response.context['form']['direction'].value(), 'outflow')
        self.assertEqual(response.context['form']['category'].value(), 'operating_expense')
        self.assertIn(
            's2',
            response.context['form'].fields['expense_category'].widget.attrs['class'],
        )
        self.assertTrue(response.context['form'].fields['expense_category'].required)
        self.assertIn(
            's2',
            response.context['form'].fields['account'].widget.attrs['class'],
        )
        self.assertContains(response, 'class="branch-expense-form"')
        self.assertContains(response, 'class="branch-expense-field"')
        self.assertContains(
            response,
            f'{reverse("documents:branch_daily_expense")}?branch={self.branch.pk}&amp;open=transaction',
        )
        self.assertNotContains(response, 'Service / customer receipt')
        self.assertContains(response, 'Record money out only')

    def test_expense_only_ledger_rejects_money_in(self):
        response = self.client.post(reverse('documents:branch_daily_expense'), {
            'branch': self.branch.pk,
            'business_date': timezone.localdate().isoformat(),
            'direction': 'inflow',
            'category': 'service_receipt',
            'description': 'Should not be recorded as an expense',
            'account': 'cash',
            'amount': '100',
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn('Expense entries must record money out.', response.context['form']['direction'].errors)
        self.assertFalse(BranchDailyTransaction.objects.exists())

    def test_daily_ledger_uses_detail_totals_in_cash_flow_without_double_counting_summary(self):
        business_date = timezone.localdate()
        BranchDailySummary.objects.create(
            branch=self.branch, business_date=business_date,
            opening_balance=Decimal('1000'), cash_inflow=Decimal('999'),
            cash_outflow=Decimal('700'), closing_balance=Decimal('1299'),
            submitted_by=self.manager,
        )
        BranchDailyTransaction.objects.create(
            branch=self.branch, business_date=business_date,
            direction='inflow', category='service_receipt',
            description='Service fee', account='cash',
            amount=Decimal('300'), entered_by=self.manager,
        )
        BranchDailyTransaction.objects.create(
            branch=self.branch, business_date=business_date,
            direction='outflow', category='operating_expense',
            description='Office supplies', account='mobile_money',
            amount=Decimal('50'), entered_by=self.manager,
        )

        response = self.client.get(reverse('documents:financial_reports'), {
            'from': business_date.isoformat(),
            'to': business_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['cash_inflow'], Decimal('300'))
        self.assertEqual(response.context['cash_outflow'], Decimal('50'))
        self.assertEqual(response.context['branch_comparison'][0]['closing_cash'], Decimal('1299'))
        self.assertEqual(response.context['transactions'].paginator.count, 2)

    def test_daily_ledger_rejects_category_direction_mismatch(self):
        response = self.client.post(reverse('documents:branch_daily_ledger'), {
            'branch': self.branch.pk,
            'business_date': timezone.localdate().isoformat(),
            'direction': 'inflow',
            'category': 'operating_expense',
            'description': 'Incorrectly classified',
            'account': 'cash',
            'amount': '100',
            'reference': '',
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors)
        self.assertFalse(BranchDailyTransaction.objects.exists())

    def test_reviewed_summary_locks_new_ledger_transactions(self):
        business_date = timezone.localdate()
        BranchDailySummary.objects.create(
            branch=self.branch, business_date=business_date,
            opening_balance=Decimal('0'), cash_inflow=Decimal('0'),
            cash_outflow=Decimal('0'), closing_balance=Decimal('0'),
            submitted_by=self.manager, reviewed_by=self.manager,
            reviewed_at=timezone.now(),
        )
        response = self.client.post(reverse('documents:branch_daily_ledger'), {
            'branch': self.branch.pk,
            'business_date': business_date.isoformat(),
            'direction': 'inflow',
            'category': 'service_receipt',
            'description': 'Late entry',
            'account': 'cash',
            'amount': '100',
            'reference': 'LATE-1',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'reviewed and locked')
        self.assertFalse(BranchDailyTransaction.objects.exists())

    def test_summary_cannot_be_reviewed_until_ledger_totals_match(self):
        business_date = timezone.localdate()
        summary = BranchDailySummary.objects.create(
            branch=self.branch, business_date=business_date,
            opening_balance=Decimal('100'), cash_inflow=Decimal('200'),
            cash_outflow=Decimal('0'), closing_balance=Decimal('300'),
            submitted_by=self.manager,
        )
        BranchDailyTransaction.objects.create(
            branch=self.branch, business_date=business_date,
            direction='inflow', category='service_receipt',
            description='Service fee', account='cash',
            amount=Decimal('150'), entered_by=self.manager,
        )
        review_url = reverse(
            'documents:review_branch_daily_summary', args=[summary.pk],
        )

        self.client.post(review_url)
        summary.refresh_from_db()
        self.assertIsNone(summary.reviewed_at)

        BranchDailySummary.objects.filter(pk=summary.pk).update(
            cash_inflow=Decimal('150'),
        )
        self.client.post(review_url)
        summary.refresh_from_db()
        self.assertIsNotNone(summary.reviewed_at)


class InternalBranchDailySummaryTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='TAXMAN Co', slug='taxman-co')
        self.branch = Branch.objects.create(
            company=self.company, name='TAXMAN', external_reporting=False,
        )
        self.manager = User.objects.create_user(
            username='taxman_manager', password='pass1234', role='manager',
            company=self.company, branch=self.branch,
        )
        self.client.force_login(self.manager)

    def test_internal_daily_summary_prefills_from_prior_balance_and_system_transactions(self):
        business_date = timezone.localdate()
        previous_summary_date = business_date - timezone.timedelta(days=2)
        BranchDailySummary.objects.create(
            branch=self.branch, business_date=previous_summary_date,
            opening_balance=Decimal('900'), cash_inflow=Decimal('100'),
            cash_outflow=Decimal('0'), closing_balance=Decimal('1000'),
            submitted_by=self.manager,
        )
        Payment.objects.create(
            amount=Decimal('300'), payment_date=business_date - timezone.timedelta(days=1),
            received_by=self.manager, branch=self.branch,
        )
        OtherIncome.objects.create(
            source_name='Previous day income', amount=Decimal('100'),
            income_date=business_date - timezone.timedelta(days=1),
            recorded_by=self.manager, branch=self.branch,
        )
        Expense.objects.create(
            expense_date=business_date - timezone.timedelta(days=1),
            description='Previous day expense', amount=Decimal('50'),
            status='approved', paid_by=self.manager, created_by=self.manager,
            branch=self.branch,
        )
        Payment.objects.create(
            amount=Decimal('400'), payment_date=business_date,
            received_by=self.manager, branch=self.branch,
        )
        OtherIncome.objects.create(
            source_name='Today income', amount=Decimal('20'),
            income_date=business_date, recorded_by=self.manager,
            branch=self.branch,
        )
        Expense.objects.create(
            expense_date=business_date, description='Today expense',
            amount=Decimal('70'), status='approved', paid_by=self.manager,
            created_by=self.manager, branch=self.branch,
        )

        response = self.client.get(reverse('documents:branch_daily_summaries'), {
            'branch': self.branch.pk,
            'date': business_date.isoformat(),
            'open': 'summary',
        })

        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertEqual(form['opening_balance'].value(), Decimal('1350'))
        self.assertEqual(form['cash_inflow'].value(), Decimal('420'))
        self.assertEqual(form['cash_outflow'].value(), Decimal('70'))
        self.assertEqual(form['closing_balance'].value(), Decimal('1700'))

    def test_summary_balance_prefill_endpoint_returns_json_without_reloading_form(self):
        today = timezone.localdate()
        Payment.objects.create(
            amount=Decimal('400'), payment_date=today,
            received_by=self.manager, branch=self.branch,
        )
        OtherIncome.objects.create(
            source_name='Prefill test income', amount=Decimal('20'),
            income_date=today, recorded_by=self.manager, branch=self.branch,
        )
        Expense.objects.create(
            expense_date=today, description='Prefill test expense',
            amount=Decimal('70'), status='approved', paid_by=self.manager,
            created_by=self.manager, branch=self.branch,
        )

        response = self.client.get(reverse('documents:branch_daily_summaries'), {
            'prefill': 'summary',
            'branch': self.branch.pk,
            'date': today.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'opening_balance': '0',
            'cash_inflow': '420.00',
            'cash_outflow': '70.00',
            'closing_balance': '350.00',
        })

        page = self.client.get(reverse('documents:branch_daily_summaries'))
        self.assertContains(page, 'data-summary-prefill-url')
        self.assertContains(page, 'fetch(form.dataset.summaryPrefillUrl')
        self.assertNotContains(page, 'window.location.search = params.toString()')

    def test_summary_balance_prefill_endpoint_rejects_an_unassigned_branch(self):
        other_branch = Branch.objects.create(
            company=self.company, name='Unassigned branch',
        )

        response = self.client.get(reverse('documents:branch_daily_summaries'), {
            'prefill': 'summary',
            'branch': other_branch.pk,
            'date': timezone.localdate().isoformat(),
        })

        self.assertEqual(response.status_code, 404)

    def test_daily_ledger_shows_taxman_system_recorded_payments(self):
        business_date = timezone.localdate()
        Payment.objects.create(
            amount=Decimal('500'), payment_date=business_date,
            received_by=self.manager, branch=self.branch,
        )

        response = self.client.get(reverse('documents:branch_daily_ledger'), {
            'branch': self.branch.pk,
            'date': business_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'title="Branch Daily Transaction Ledger"')
        self.assertContains(response, 'Customer payment')
        self.assertContains(response, 'Direct payment')
        self.assertEqual(response.context['total_inflow'], Decimal('500'))

    def test_company_admin_ledger_uses_active_branch_workspace_only(self):
        today = timezone.localdate()
        other_branch = Branch.objects.create(
            company=self.company,
            name='Other office',
            external_reporting=True,
        )
        entry = BranchDailyTransaction.objects.create(
            branch=other_branch,
            business_date=today,
            direction='inflow',
            category='service_receipt',
            description='Other branch daily receipt',
            account='cash',
            amount=Decimal('250'),
            entered_by=self.manager,
        )
        admin = User.objects.create_user(
            username='ledger_company_admin',
            password='pass1234',
            role='admin',
            company=self.company,
            branch=self.branch,
        )
        self.client.force_login(admin)
        session = self.client.session
        session['active_branch_id'] = self.branch.pk
        session.save()

        response = self.client.get(reverse('documents:branch_daily_ledger'), {
            'date': today.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['selected_branch'], self.branch)
        self.assertEqual(response.context['transactions'].paginator.count, 0)
        self.assertNotContains(response, 'Other branch daily receipt')
        edit_response = self.client.get(reverse(
            'documents:ledger_transaction_edit',
            args=['daily_entry', entry.pk],
        ))
        self.assertEqual(edit_response.status_code, 404)

    def test_branch_user_ledger_hides_other_branch_transactions(self):
        today = timezone.localdate()
        other_branch = Branch.objects.create(
            company=self.company,
            name='Other external office',
            external_reporting=True,
        )
        entry = BranchDailyTransaction.objects.create(
            branch=other_branch,
            business_date=today,
            direction='inflow',
            category='service_receipt',
            description='Shared branch visibility test',
            account='cash',
            amount=Decimal('125'),
            entered_by=self.manager,
        )

        response = self.client.get(reverse('documents:branch_daily_ledger'), {
            'date': today.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['selected_branch'], self.branch)
        self.assertEqual(response.context['transactions'].paginator.count, 0)
        self.assertNotContains(response, 'Shared branch visibility test')
        self.assertNotIn(
            other_branch,
            response.context['external_branches'],
        )

    def test_daily_ledger_period_dropdown_filters_all_five_periods(self):
        today = timezone.localdate()
        month_start = date(today.year, today.month, 1)
        last_month_end = month_start - timezone.timedelta(days=1)
        candidate_dates = {
            today,
            today - timezone.timedelta(days=1),
            today - timezone.timedelta(days=today.weekday()),
            month_start,
            last_month_end,
        }
        payments_by_date = {}
        for index, payment_date in enumerate(sorted(candidate_dates)):
            payment = Payment.objects.create(
                amount=Decimal('10'),
                payment_date=payment_date,
                reference=f'PERIOD-{index}',
                received_by=self.manager,
                branch=self.branch,
            )
            payments_by_date[payment_date] = payment

        period_bounds = {
            'today': (today, today),
            'yesterday': (
                today - timezone.timedelta(days=1),
                today - timezone.timedelta(days=1),
            ),
            'this_week': (
                today - timezone.timedelta(days=today.weekday()),
                today,
            ),
            'this_month': (month_start, today),
            'last_month': (date(last_month_end.year, last_month_end.month, 1), last_month_end),
        }
        for period, (date_from, date_to) in period_bounds.items():
            with self.subTest(period=period):
                response = self.client.get(
                    reverse('documents:branch_daily_ledger'),
                    {'period': period},
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context['period'], period)
                self.assertEqual(response.context['date_from'], date_from)
                self.assertEqual(response.context['date_to'], date_to)
                rows = list(response.context['transactions'])
                expected_dates = {
                    payment_date for payment_date in payments_by_date
                    if date_from <= payment_date <= date_to
                }
                self.assertEqual(
                    {row['business_date'] for row in rows},
                    expected_dates,
                )
                self.assertEqual(
                    response.context['total_inflow'],
                    Decimal('10') * len(expected_dates),
                )
                self.assertContains(response, 'Today')
                self.assertContains(response, 'Yesterday')
                self.assertContains(response, 'This week')
                self.assertContains(response, 'This month')
                self.assertContains(response, 'Last month')
                self.assertContains(response, 'ledger-period-menu')
                self.assertNotContains(response, 'All accessible branches')
                self.assertNotContains(response, 'id="ledger-date"')

    def test_daily_ledger_defaults_to_this_month(self):
        today = timezone.localdate()
        month_start = date(today.year, today.month, 1)
        Payment.objects.create(
            amount=Decimal('25'), payment_date=month_start,
            received_by=self.manager, branch=self.branch,
        )
        Payment.objects.create(
            amount=Decimal('50'),
            payment_date=month_start - timezone.timedelta(days=1),
            received_by=self.manager, branch=self.branch,
        )

        response = self.client.get(reverse('documents:branch_daily_ledger'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['period'], 'this_month')
        self.assertEqual(response.context['date_from'], month_start)
        self.assertEqual(response.context['date_to'], today)
        self.assertEqual(response.context['transactions'].paginator.count, 1)
        self.assertEqual(response.context['total_inflow'], Decimal('25'))
        self.assertContains(response, 'This month')

    def test_expense_form_submission_appears_pending_then_updates_ledger_on_approval(self):
        business_date = timezone.localdate()
        category = ExpenseCategory.objects.create(name='Ledger Approval Test')
        create_response = self.client.post(reverse('expenses:create'), {
            'expense_date': business_date.isoformat(),
            'category': category.pk,
            'description': 'Branch electricity',
            'amount': '25000',
            'payment_method': 'cash',
        })

        self.assertEqual(create_response.status_code, 302)
        expense = Expense.objects.get(description='Branch electricity')
        self.assertEqual(expense.branch, self.branch)
        ledger_url = reverse('documents:branch_daily_ledger')
        ledger_response = self.client.get(ledger_url, {
            'branch': self.branch.pk,
            'date': business_date.isoformat(),
        })

        self.assertEqual(ledger_response.status_code, 200)
        self.assertEqual(ledger_response.context['transactions'].paginator.count, 1)
        self.assertEqual(ledger_response.context['transactions'][0]['type'], 'Pending expense')
        self.assertEqual(ledger_response.context['total_outflow'], Decimal('0'))

        self.client.post(reverse('expenses:approve', args=[expense.pk]))
        ledger_response = self.client.get(ledger_url, {
            'branch': self.branch.pk,
            'date': business_date.isoformat(),
        })

        self.assertEqual(ledger_response.context['transactions'].paginator.count, 1)
        self.assertEqual(ledger_response.context['transactions'][0]['type'], 'Approved expense')
        self.assertEqual(ledger_response.context['total_outflow'], Decimal('25000'))

    def test_daily_entry_includes_taxman_and_replaces_same_day_transactions_in_reports(self):
        entry_response = self.client.get(reverse('documents:branch_daily_summaries'))
        self.assertEqual(entry_response.status_code, 200)
        self.assertEqual(entry_response.context['form']['branch'].value(), self.branch.pk)
        self.assertContains(entry_response, 'TAXMAN')

        business_date = timezone.localdate()
        Payment.objects.create(
            amount=Decimal('999'), payment_date=business_date,
            received_by=self.manager, branch=self.branch,
        )
        save_response = self.client.post(reverse('documents:branch_daily_summaries'), {
            'branch': self.branch.pk,
            'business_date': business_date.isoformat(),
            'opening_balance': '1000',
            'cash_inflow': '400',
            'cash_outflow': '100',
            'closing_balance': '1300',
            'notes': '',
        })
        self.assertEqual(save_response.status_code, 302)

        response = self.client.get(reverse('documents:financial_reports'), {
            'from': business_date.isoformat(),
            'to': business_date.isoformat(),
            'branch': self.branch.pk,
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['customer_receipts'], Decimal('400'))
        self.assertEqual(response.context['cash_outflow'], Decimal('100'))
        self.assertEqual(response.context['opening_cash'], Decimal('1000'))
        self.assertEqual(response.context['closing_cash'], Decimal('1300'))
        self.assertEqual(response.context['transactions'].paginator.count, 1)


class BranchAccountingReportTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(
            name='Branch Accounting Co', slug='branch-accounting',
        )
        self.branch = Branch.objects.create(
            company=self.company, name='TAXMAN',
        )
        self.external_branch = Branch.objects.create(
            company=self.company, name='ABA UGANDA', external_reporting=True,
        )
        self.user = User.objects.create_user(
            username='accounting_manager', password='pass1234',
            role='manager', company=self.company, branch=self.branch,
        )
        self.client.force_login(self.user)
        self.client_obj = Client.objects.create(
            full_name='Balance Sheet Client',
            phone_primary='+256700000090',
            branch=self.branch,
            created_by=self.user,
        )

    def test_account_statement_redirects_when_branch_is_outside_user_scope(self):
        today = timezone.localdate()
        statement_url = reverse('documents:branch_account_statement')
        response = self.client.get(statement_url, {
            'branch': self.external_branch.pk,
            'from': today.isoformat(),
            'to': today.isoformat(),
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.redirect_chain[0][0],
            f'{statement_url}?from={today.isoformat()}&to={today.isoformat()}',
        )
        self.assertEqual(response.context['selected_branch'], self.branch)
        self.assertTrue(any(
            'not available in your current workspace' in str(message)
            for message in response.context['messages']
        ))

    def test_detailed_balance_sheet_uses_receivables_wip_and_manual_balances(self):
        today = timezone.localdate()
        invoice = Invoice.objects.create(
            client=self.client_obj,
            branch=self.branch,
            due_date=today + timezone.timedelta(days=14),
            subtotal=Decimal('1000'),
            grand_total=Decimal('1000'),
            status='sent',
            created_by=self.user,
        )
        Payment.objects.create(
            invoice=invoice, amount=Decimal('200'), payment_date=today,
            method='cash', received_by=self.user, branch=self.branch,
        )
        job = JobCard.objects.create(
            client=self.client_obj, branch=self.branch, status='in_progress',
            created_by=self.user,
        )
        JobCardLineItem.objects.create(
            job_card=job, negotiated_price=Decimal('500'),
            vat_amount=Decimal('0'), status='not_handled',
        )
        BranchBalanceSheetEntry.objects.create(
            branch=self.branch, account_name='Cash at hand',
            category='cash_on_hand', amount=Decimal('5000'),
            as_of_date=today, entered_by=self.user,
        )
        BranchBalanceSheetEntry.objects.create(
            branch=self.branch, account_name='Main supplier',
            category='creditor', amount=Decimal('100'),
            as_of_date=today, entered_by=self.user,
        )
        BranchBalanceSheetEntry.objects.create(
            branch=self.branch, account_name='Opening capital',
            category='owner_capital', amount=Decimal('2000'),
            as_of_date=today, entered_by=self.user,
        )

        response = self.client.get(reverse('documents:balance_sheet_report'), {
            'branch': self.branch.pk,
            'from': today.isoformat(),
            'to': today.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['accounts_receivable'], Decimal('800'))
        self.assertEqual(response.context['work_in_progress'], Decimal('500'))
        self.assertEqual(response.context['total_assets'], Decimal('6300'))
        self.assertEqual(response.context['total_liabilities'], Decimal('100'))
        self.assertEqual(response.context['total_equity'], Decimal('2200'))
        self.assertEqual(response.context['balance_difference'], Decimal('4000'))
        self.assertContains(response, 'contract-value estimate')
        self.assertContains(response, 'Main supplier')

        save_response = self.client.post(
            reverse('documents:balance_sheet_report'), {
                'branch': self.branch.pk,
                'as_of_date': today.isoformat(),
                'category': 'fixed_asset',
                'account_name': 'Office equipment',
                'amount': '750',
                'notes': 'Dated opening balance',
            },
        )
        self.assertEqual(save_response.status_code, 302)
        self.assertTrue(BranchBalanceSheetEntry.objects.filter(
            branch=self.branch, account_name='Office equipment',
            category='fixed_asset', amount=Decimal('750'),
        ).exists())

    def test_account_statement_and_transfer_keep_bank_deposits_out_of_expenses(self):
        today = timezone.localdate()
        Payment.objects.create(
            amount=Decimal('150'), payment_date=today, method='cash',
            received_by=self.user, branch=self.branch,
        )
        transfer = self.client.post(
            reverse('documents:branch_account_transfer'), {
                'branch': self.branch.pk,
                'transfer_date': today.isoformat(),
                'source_account': 'cash',
                'destination_account': 'bank',
                'amount': '50',
                'description': 'Daily banking',
                'reference': 'BANK-001',
            },
        )

        self.assertEqual(transfer.status_code, 302)
        statement = self.client.get(reverse('documents:branch_account_statement'), {
            'branch': self.branch.pk,
            'from': today.isoformat(),
            'to': today.isoformat(),
        })
        balance_sheet = self.client.get(reverse('documents:balance_sheet_report'), {
            'branch': self.branch.pk,
            'from': today.isoformat(),
            'to': today.isoformat(),
        })
        ledger = self.client.get(reverse('documents:branch_daily_ledger'), {
            'branch': self.branch.pk,
            'date': today.isoformat(),
        })

        self.assertEqual(statement.status_code, 200)
        self.assertContains(statement, 'floatingAccountTransferButton')
        self.assertContains(statement, 'aria-label="Record a payment"')
        self.assertContains(statement, 'aria-label="Record Bank Transfer"')
        self.assertContains(statement, "overlay.classList.add('open')")
        self.assertNotContains(statement, '<span>Record Payment</span>')
        self.assertNotContains(statement, '<span>Record Expense</span>')
        self.assertNotContains(statement, '<span>Bank transfer</span>')
        self.assertEqual(statement.context['total_inflow'], Decimal('200'))
        self.assertEqual(statement.context['total_outflow'], Decimal('50'))
        self.assertContains(statement, 'Daily banking')
        self.assertEqual(
            balance_sheet.context['cash_account_totals']['cash_on_hand'],
            Decimal('100'),
        )
        self.assertEqual(
            balance_sheet.context['cash_account_totals']['bank_deposit'],
            Decimal('50'),
        )
        self.assertEqual(ledger.context['total_inflow'], Decimal('150'))
        self.assertEqual(ledger.context['total_outflow'], Decimal('50'))
        self.assertContains(ledger, 'Bank deposit transfer')
        transfer_rows = [
            row for row in ledger.context['transactions']
            if row['type'] == 'Bank deposit transfer'
        ]
        self.assertEqual(len(transfer_rows), 1)
        self.assertEqual(transfer_rows[0]['inflow'], Decimal('0'))
        self.assertEqual(transfer_rows[0]['outflow'], Decimal('50'))
        self.assertEqual(transfer_rows[0]['transfer_amount'], Decimal('50'))
        self.assertEqual(
            sum(row['outflow'] for row in transfer_rows),
            Decimal('50'),
        )
        self.assertContains(ledger, 'Transfer amount:')
        self.assertFalse(Expense.objects.exists())

    def test_mobile_money_bank_deposit_counts_as_ledger_money_out(self):
        today = timezone.localdate()
        BranchAccountTransfer.objects.create(
            branch=self.branch,
            transfer_date=today,
            source_account='mobile_money',
            destination_account='bank',
            amount=Decimal('75'),
            description='Mobile money deposit',
            entered_by=self.user,
        )

        response = self.client.get(reverse('documents:branch_daily_ledger'), {
            'branch': self.branch.pk,
            'date': today.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_outflow'], Decimal('75'))
        transfer_row = next(
            row for row in response.context['transactions']
            if row['record_type'] == 'transfer'
        )
        self.assertEqual(transfer_row['outflow'], Decimal('75'))

    def test_account_transfer_records_bank_charges_as_expense(self):
        today = timezone.localdate()
        url = f"{reverse('documents:branch_account_transfer')}?popover=1"
        response = self.client.post(
            url,
            {
                'branch': self.branch.pk,
                'transfer_date': today.isoformat(),
                'source_account': 'cash',
                'destination_account': 'bank',
                'amount': '50000',
                'bank_charges': '1250.50',
                'description': 'Daily banking',
                'reference': 'BANK-FEE-001',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(
            response.content,
            {
                'message': (
                    'Bank deposit recorded. Bank charges of UGX 1,250.50 '
                    'were recorded as an expense.'
                ),
            },
        )
        transfer = BranchAccountTransfer.objects.get(reference='BANK-FEE-001')
        charge = Expense.objects.get(reference='BANK-FEE-001')
        self.assertEqual(transfer.amount, Decimal('50000'))
        self.assertEqual(charge.category.name, 'Bank Charges')
        self.assertEqual(charge.amount, Decimal('1250.50'))
        self.assertEqual(charge.branch, self.branch)
        self.assertEqual(charge.expense_date, today)
        self.assertEqual(charge.payment_method, 'bank_transfer')
        self.assertEqual(charge.paid_by, self.user)
        self.assertEqual(charge.created_by, self.user)
        self.assertEqual(charge.status, 'submitted')
        self.assertIn('BANK-FEE-001', charge.description)

    def test_account_transfer_popover_loads_validates_and_records(self):
        today = timezone.localdate()
        url = f"{reverse('documents:branch_account_transfer')}?popover=1"
        form_response = self.client.get(url, {'branch': self.branch.pk})

        self.assertEqual(form_response.status_code, 200)
        self.assertContains(form_response, 'Record Bank Transfer')
        self.assertContains(form_response, 'data-branch-transfer-form')
        self.assertContains(form_response, 'name="bank_charges"')
        self.assertEqual(form_response.context['selected_branch'], self.branch)

        invalid_response = self.client.post(
            url, {
                'branch': self.branch.pk,
                'transfer_date': today.isoformat(),
                'source_account': 'cash',
                'destination_account': 'bank',
                'amount': '',
                'description': 'Daily banking',
                'reference': '',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(invalid_response.status_code, 400)
        self.assertContains(invalid_response, 'data-branch-transfer-form', status_code=400)

        same_account_response = self.client.post(
            url, {
                'branch': self.branch.pk,
                'transfer_date': today.isoformat(),
                'source_account': 'cash',
                'destination_account': 'cash',
                'amount': '25',
                'description': 'Invalid transfer',
                'reference': '',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(same_account_response.status_code, 400)
        self.assertContains(
            same_account_response,
            'Choose an account different from the source account.',
            status_code=400,
        )

        save_response = self.client.post(
            url, {
                'branch': self.branch.pk,
                'transfer_date': today.isoformat(),
                'source_account': 'cash',
                'destination_account': 'bank',
                'amount': '25',
                'bank_charges': '0',
                'description': 'Daily banking',
                'reference': 'BANK-POPOVER-001',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(save_response.status_code, 200)
        self.assertEqual(
            save_response.json()['message'],
            'Bank deposit recorded.',
        )
        self.assertTrue(BranchAccountTransfer.objects.filter(
            branch=self.branch, reference='BANK-POPOVER-001',
            amount=Decimal('25'),
        ).exists())
        self.assertFalse(Expense.objects.exists())

    def test_bank_statement_and_cash_flow_show_both_sides_of_transfers(self):
        today = timezone.localdate()
        for source, destination, amount, reference in (
            ('cash', 'bank', '50', 'BANK-IN-001'),
            ('bank', 'cash', '20', 'BANK-OUT-001'),
        ):
            response = self.client.post(
                reverse('documents:branch_account_transfer'),
                {
                    'branch': self.branch.pk,
                    'transfer_date': today.isoformat(),
                    'source_account': source,
                    'destination_account': destination,
                    'amount': amount,
                    'description': 'Test account movement',
                    'reference': reference,
                },
            )
            self.assertEqual(response.status_code, 302)

        Payment.objects.create(
            amount=Decimal('30'), payment_date=today, method='bank_transfer',
            received_by=self.user, branch=self.branch,
        )
        Payment.objects.create(
            amount=Decimal('150'), payment_date=today, method='cash',
            received_by=self.user, branch=self.branch,
        )
        Expense.objects.create(
            expense_date=today,
            description='Bank-paid expense',
            amount=Decimal('10'),
            status='approved',
            payment_method='bank_transfer',
            paid_by=self.user,
            created_by=self.user,
            approved_by=self.user,
            branch=self.branch,
        )

        params = {
            'branch': self.branch.pk,
            'from': today.isoformat(),
            'to': today.isoformat(),
        }
        bank_statement = self.client.get(
            reverse('documents:branch_bank_statement'), params,
        )
        cash_flow = self.client.get(
            reverse('documents:financial_reports'),
            {**params, 'record_type': 'transfer'},
        )
        ledger = self.client.get(
            reverse('documents:branch_daily_ledger'),
            {'branch': self.branch.pk, 'date': today.isoformat()},
        )
        balance_sheet = self.client.get(
            reverse('documents:balance_sheet_report'), params,
        )

        self.assertEqual(bank_statement.status_code, 200)
        self.assertEqual(bank_statement.context['total_inflow'], Decimal('80'))
        self.assertEqual(bank_statement.context['total_outflow'], Decimal('30'))
        self.assertContains(bank_statement, 'Bank Statement')
        self.assertContains(bank_statement, 'Bank-paid expense')
        self.assertEqual(cash_flow.context['transactions'].paginator.count, 4)
        self.assertEqual(cash_flow.context['cash_inflow'], Decimal('180'))
        self.assertEqual(cash_flow.context['cash_outflow'], Decimal('10'))
        self.assertEqual(
            sum(row['inflow'] for row in cash_flow.context['transactions']),
            Decimal('70'),
        )
        ledger_transfers = [
            row for row in ledger.context['transactions']
            if row['type'] in (
                'Bank deposit transfer', 'Bank withdrawal transfer',
            )
        ]
        self.assertEqual(len(ledger_transfers), 2)
        self.assertEqual(
            sum(row['inflow'] for row in ledger_transfers),
            Decimal('0'),
        )
        self.assertEqual(
            sum(row['outflow'] for row in ledger_transfers),
            Decimal('50'),
        )
        self.assertEqual(
            sum(row['transfer_amount'] for row in ledger_transfers),
            Decimal('70'),
        )
        self.assertEqual(
            sum(row['outflow'] for row in cash_flow.context['transactions']),
            Decimal('70'),
        )
        self.assertEqual(
            balance_sheet.context['cash_account_totals']['cash_on_hand'],
            Decimal('120'),
        )
        self.assertEqual(
            balance_sheet.context['cash_account_totals']['bank_deposit'],
            Decimal('50'),
        )

    def test_branch_navigation_shows_relevant_modules_for_each_workspace(self):
        self.user.branch = self.external_branch
        self.user.save(update_fields=['branch'])
        external_response = self.client.get(
            reverse('documents:branch_account_statement'),
        )

        self.assertEqual(external_response.status_code, 200)
        self.assertContains(external_response, 'Daily Summaries')
        self.assertContains(external_response, 'Daily Transaction Ledger')
        self.assertContains(external_response, 'Engagements')
        self.assertContains(external_response, 'Compliance')
        self.assertNotContains(external_response, 'Monthly Report')
        self.assertNotContains(external_response, '>Expenses</span>')

        self.user.branch = self.branch
        self.user.save(update_fields=['branch'])
        internal_response = self.client.get(
            reverse('documents:branch_account_statement'),
        )
        self.assertContains(internal_response, 'Monthly Report')
        self.assertContains(internal_response, '>Expenses</span>')
        self.assertContains(internal_response, 'Daily Summaries')
        self.assertContains(internal_response, 'Daily Transaction Ledger')


class LedgerTransactionManagementTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(
            name='Ledger Controls Co', slug='ledger-controls',
        )
        self.branch = Branch.objects.create(
            company=self.company, name='TAXMAN', external_reporting=False,
        )
        self.external_branch = Branch.objects.create(
            company=self.company, name='PRIME FOCUS', external_reporting=True,
        )
        self.admin = User.objects.create_user(
            username='ledger_admin', password='pass1234', role='admin',
            company=self.company, branch=self.branch,
        )
        self.client.force_login(self.admin)
        self.today = timezone.localdate()
        self.category = ExpenseCategory.objects.create(
            name='Ledger management test expense',
        )

    def test_admin_and_ceo_all_branches_workspace_shows_all_branch_ledger_rows(self):
        Payment.objects.create(
            amount=Decimal('15'), payment_date=self.today,
            received_by=self.admin, branch=self.branch,
        )
        BranchDailyTransaction.objects.create(
            branch=self.external_branch,
            business_date=self.today,
            direction='inflow',
            category='service_receipt',
            description='Another branch ledger entry',
            account='cash',
            amount=Decimal('25'),
            entered_by=self.admin,
        )

        for role in ('admin', 'ceo'):
            with self.subTest(role=role):
                self.admin.role = role
                self.admin.save(update_fields=['role'])
                response = self.client.get(
                    reverse('documents:branch_daily_ledger'),
                    {'date': self.today.isoformat()},
                )

                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.context['selected_branch'])
                self.assertTrue(response.context['show_all_branches'])
                self.assertEqual(
                    response.context['transactions'].paginator.count,
                    2,
                )
                self.assertEqual(
                    response.context['total_inflow'],
                    Decimal('40'),
                )
                self.assertContains(response, 'Another branch ledger entry')

        branch_response = self.client.get(
            reverse('documents:branch_daily_ledger'),
            {'branch': self.branch.pk, 'date': self.today.isoformat()},
        )

        self.assertEqual(branch_response.status_code, 200)
        self.assertEqual(branch_response.context['selected_branch'], self.branch)
        self.assertEqual(branch_response.context['transactions'].paginator.count, 1)
        self.assertEqual(branch_response.context['total_inflow'], Decimal('15'))

    def _record_fixtures(self):
        return [
            (
                'daily_entry',
                BranchDailyTransaction.objects.create(
                    branch=self.external_branch,
                    business_date=self.today,
                    direction='inflow',
                    category='service_receipt',
                    description='Daily entry before edit',
                    account='cash',
                    amount=Decimal('10'),
                    entered_by=self.admin,
                ),
                {
                    'branch': self.external_branch.pk,
                    'business_date': self.today.isoformat(),
                    'direction': 'inflow',
                    'category': 'service_receipt',
                    'description': 'Daily entry after edit',
                    'account': 'cash',
                    'amount': '11',
                    'reference': '',
                },
                'branch_daily_transaction',
            ),
            (
                'payment',
                Payment.objects.create(
                    amount=Decimal('10'), payment_date=self.today,
                    received_by=self.admin, branch=self.branch,
                ),
                {
                    'amount': '11',
                    'payment_date': self.today.isoformat(),
                    'method': 'cash',
                    'reference': '',
                    'notes': '',
                },
                'payment',
            ),
            (
                'other_income',
                OtherIncome.objects.create(
                    source_name='Test source', category='other',
                    amount=Decimal('10'), income_date=self.today,
                    recorded_by=self.admin, branch=self.branch,
                ),
                {
                    'source_name': 'Edited test source',
                    'category': 'other',
                    'amount': '11',
                    'income_date': self.today.isoformat(),
                    'collection_method': 'cash',
                    'reference': '',
                    'description': '',
                },
                'other_income',
            ),
            (
                'expense',
                Expense.objects.create(
                    expense_date=self.today, category=self.category,
                    description='Expense before edit', amount=Decimal('10'),
                    status='approved', payment_method='cash',
                    created_by=self.admin, approved_by=self.admin,
                    branch=self.branch,
                ),
                {
                    'expense_date': self.today.isoformat(),
                    'category': self.category.pk,
                    'description': 'Expense after edit',
                    'amount': '11',
                    'payment_method': 'cash',
                    'reference': '',
                },
                'expense',
            ),
            (
                'transfer',
                BranchAccountTransfer.objects.create(
                    branch=self.branch, transfer_date=self.today,
                    source_account='cash', destination_account='bank',
                    amount=Decimal('10'), description='Transfer before edit',
                    entered_by=self.admin,
                ),
                {
                    'branch': self.branch.pk,
                    'transfer_date': self.today.isoformat(),
                    'source_account': 'cash',
                    'destination_account': 'bank',
                    'amount': '11',
                    'description': 'Transfer after edit',
                    'reference': '',
                },
                'branch_account_transfer',
            ),
            (
                'summary',
                BranchDailySummary.objects.create(
                    branch=self.branch, business_date=self.today,
                    opening_balance=Decimal('10'), cash_inflow=Decimal('10'),
                    cash_outflow=Decimal('0'), closing_balance=Decimal('20'),
                    submitted_by=self.admin,
                ),
                {
                    'branch': self.branch.pk,
                    'business_date': self.today.isoformat(),
                    'opening_balance': '10',
                    'cash_inflow': '11',
                    'cash_outflow': '0',
                    'closing_balance': '21',
                    'notes': '',
                },
                'branch_daily_summary',
            ),
        ]

    def test_admin_can_edit_delete_and_audit_each_ledger_record_type(self):
        for record_type, record, payload, audit_name in self._record_fixtures():
            with self.subTest(record_type=record_type):
                response = self.client.post(
                    reverse(
                        'documents:ledger_transaction_edit',
                        args=[record_type, record.pk],
                    ),
                    payload,
                )
                self.assertEqual(response.status_code, 302)
                record.refresh_from_db()
                edited_amount = (
                    record.cash_inflow
                    if record_type == 'summary'
                    else record.amount
                )
                self.assertEqual(edited_amount, Decimal('11'))
                if record_type == 'expense':
                    self.assertEqual(record.status, 'submitted')
                    self.assertIsNone(record.approved_by)
                self.assertTrue(AuditLog.objects.filter(
                    model_name=audit_name,
                    object_id=str(record.pk),
                    action='UPDATE',
                    changed_by=self.admin,
                ).exists())

                response = self.client.post(reverse(
                    'documents:ledger_transaction_delete',
                    args=[record_type, record.pk],
                ))
                self.assertEqual(response.status_code, 302)
                self.assertFalse(type(record).objects.filter(pk=record.pk).exists())
                self.assertTrue(AuditLog.objects.filter(
                    model_name=audit_name,
                    object_id=str(record.pk),
                    action='DELETE',
                    changed_by=self.admin,
                ).exists())

    def test_income_payment_and_expense_edits_reject_nonpositive_amounts(self):
        for record_type, record, payload, _ in self._record_fixtures():
            if record_type not in ('payment', 'other_income', 'expense'):
                continue
            with self.subTest(record_type=record_type):
                payload['amount'] = '0'
                response = self.client.post(
                    reverse(
                        'documents:ledger_transaction_edit',
                        args=[record_type, record.pk],
                    ),
                    payload,
                )

                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['form'].has_error('amount'))
                record.refresh_from_db()
                self.assertEqual(record.amount, Decimal('10'))

    def test_branch_transaction_edit_uses_compact_labeled_grid(self):
        entry = BranchDailyTransaction.objects.create(
            branch=self.external_branch, business_date=self.today,
            direction='inflow', category='service_receipt',
            description='Compact form test', account='cash',
            amount=Decimal('10'), entered_by=self.admin,
        )

        response = self.client.get(reverse(
            'documents:ledger_transaction_edit',
            args=['daily_entry', entry.pk],
        ))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="form-grid-2"')
        self.assertContains(response, 'class="ledger-edit-form"')
        self.assertContains(response, 'class="field-span-2"')
        self.assertContains(response, 'Save changes')

    def test_branch_expense_can_create_and_save_shared_expense_category(self):
        create_response = self.client.post(
            reverse('expenses:category_create'),
            {
                'name': 'Printer supplies',
                'description': 'Printing materials',
                'is_active': 'true',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(create_response.status_code, 200)
        self.assertTrue(create_response.json()['success'])
        category = ExpenseCategory.objects.get(name='Printer supplies')
        form_response = self.client.get(
            reverse('documents:branch_daily_expense'),
            {'branch': self.external_branch.pk, 'open': 'transaction'},
        )
        self.assertEqual(form_response.status_code, 200)
        self.assertIn(
            category,
            form_response.context['form'].fields['expense_category'].queryset,
        )
        self.assertContains(form_response, 'id="openExpenseCategoryModal"')
        self.assertContains(form_response, 'Add expense category')
        expense_form_html = form_response.content.decode()
        category_field_start = expense_form_html.index(
            'class="quick-payment-select-row branch-expense-category-row"',
        )
        category_select_position = expense_form_html.index(
            'id="id_expense_category"', category_field_start,
        )
        add_button_position = expense_form_html.index(
            'id="openExpenseCategoryModal"', category_field_start,
        )
        category_field_end = expense_form_html.index('</div>', category_field_start)
        self.assertLess(category_select_position, add_button_position)
        self.assertLess(add_button_position, category_field_end)

        save_response = self.client.post(
            reverse('documents:branch_daily_expense'),
            {
                'branch': self.external_branch.pk,
                'business_date': self.today.isoformat(),
                'direction': 'outflow',
                'category': 'operating_expense',
                'expense_category': category.pk,
                'description': 'Toner purchase',
                'account': 'cash',
                'amount': '45',
                'reference': 'BR-EXP-CATEGORY-001',
            },
        )

        self.assertEqual(save_response.status_code, 302)
        entry = BranchDailyTransaction.objects.get(
            reference='BR-EXP-CATEGORY-001',
        )
        self.assertEqual(entry.expense_category, category)
        self.assertEqual(entry.display_category, 'Printer supplies')
        ledger_response = self.client.get(
            reverse('documents:branch_daily_ledger'),
            {'branch': self.external_branch.pk, 'date': self.today.isoformat()},
        )
        self.assertEqual(ledger_response.status_code, 200)
        self.assertEqual(
            ledger_response.context['transactions'][0]['type'],
            'Printer supplies',
        )

    def test_ceo_and_admin_must_choose_branch_before_ledger_entry(self):
        category = ExpenseCategory.objects.create(
            name='Branch selection test expense',
        )
        for role in ('admin', 'ceo'):
            with self.subTest(role=role):
                company = Company.objects.create(
                    name=f'{role.title()} Single Branch Co',
                    slug=f'{role}-single-branch',
                )
                branch = Branch.objects.create(
                    company=company,
                    name='External Branch',
                    external_reporting=True,
                )
                leader = User.objects.create_user(
                    username=f'{role}_single_branch',
                    password='pass1234',
                    role=role,
                    company=company,
                    branch=branch,
                )
                self.client.force_login(leader)

                response = self.client.get(
                    reverse('documents:branch_daily_expense'),
                    {'open': 'transaction'},
                )

                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.context['form']['branch'].value())
                self.assertTrue(response.context['form'].fields['branch'].required)

                transaction_response = self.client.get(
                    reverse('documents:branch_daily_ledger'),
                    {'open': 'transaction'},
                )
                self.assertEqual(transaction_response.status_code, 200)
                self.assertIsNone(
                    transaction_response.context['form']['branch'].value(),
                )

                post_response = self.client.post(
                    reverse('documents:branch_daily_expense'),
                    {
                        'business_date': self.today.isoformat(),
                        'direction': 'outflow',
                        'category': 'operating_expense',
                        'expense_category': category.pk,
                        'description': 'Must select a branch',
                        'account': 'cash',
                        'amount': '25',
                        'reference': '',
                    },
                )

                self.assertEqual(post_response.status_code, 200)
                self.assertTrue(post_response.context['form'].has_error('branch'))
                self.assertFalse(BranchDailyTransaction.objects.exists())

    def test_ceo_can_manage_transactions_and_transfer_actions_are_not_duplicated(self):
        self.admin.role = 'ceo'
        self.admin.save(update_fields=['role'])
        transfer = BranchAccountTransfer.objects.create(
            branch=self.branch, transfer_date=self.today,
            source_account='cash', destination_account='bank',
            amount=Decimal('10'), description='Ledger transfer',
            entered_by=self.admin,
        )

        response = self.client.get(reverse('documents:branch_daily_ledger'), {
            'branch': self.branch.pk,
            'date': self.today.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        transfer_rows = [
            row for row in response.context['transactions']
            if row['record_type'] == 'transfer'
        ]
        self.assertEqual(len(transfer_rows), 1)
        self.assertTrue(transfer_rows[0]['can_edit'])
        self.assertContains(response, f'/transactions/transfer/{transfer.pk}/edit/')

    def test_non_admin_cannot_manage_ledger_transactions(self):
        manager = User.objects.create_user(
            username='ledger_manager', password='pass1234', role='manager',
            company=self.company, branch=self.branch,
        )
        entry = BranchDailyTransaction.objects.create(
            branch=self.external_branch, business_date=self.today,
            direction='inflow', category='service_receipt',
            description='Protected entry', account='cash',
            amount=Decimal('10'), entered_by=self.admin,
        )
        self.client.force_login(manager)

        edit_response = self.client.get(reverse(
            'documents:ledger_transaction_edit',
            args=['daily_entry', entry.pk],
        ))
        delete_response = self.client.post(reverse(
            'documents:ledger_transaction_delete',
            args=['daily_entry', entry.pk],
        ))

        self.assertEqual(edit_response.status_code, 403)
        self.assertEqual(delete_response.status_code, 403)
        self.assertTrue(BranchDailyTransaction.objects.filter(pk=entry.pk).exists())

    def test_admin_cannot_access_another_company_transaction(self):
        other_company = Company.objects.create(
            name='Other Ledger Co', slug='other-ledger',
        )
        other_branch = Branch.objects.create(
            company=other_company, name='Other Branch', external_reporting=True,
        )
        entry = BranchDailyTransaction.objects.create(
            branch=other_branch, business_date=self.today,
            direction='inflow', category='service_receipt',
            description='Another company entry', account='cash',
            amount=Decimal('10'), entered_by=self.admin,
        )

        response = self.client.get(reverse(
            'documents:ledger_transaction_edit',
            args=['daily_entry', entry.pk],
        ))

        self.assertEqual(response.status_code, 404)

    def test_reviewed_day_blocks_edit_and_delete(self):
        summary = BranchDailySummary.objects.create(
            branch=self.branch, business_date=self.today,
            opening_balance=Decimal('0'), cash_inflow=Decimal('0'),
            cash_outflow=Decimal('0'), closing_balance=Decimal('0'),
            submitted_by=self.admin, reviewed_by=self.admin,
            reviewed_at=timezone.now(),
        )
        payment = Payment.objects.create(
            amount=Decimal('10'), payment_date=self.today,
            received_by=self.admin, branch=self.branch,
        )

        edit_response = self.client.post(
            reverse(
                'documents:ledger_transaction_edit',
                args=['payment', payment.pk],
            ),
            {
                'amount': '20',
                'payment_date': self.today.isoformat(),
                'method': 'cash',
                'reference': '',
                'notes': '',
            },
        )
        delete_response = self.client.post(reverse(
            'documents:ledger_transaction_delete',
            args=['payment', payment.pk],
        ))

        self.assertEqual(edit_response.status_code, 200)
        self.assertContains(edit_response, 'reviewed and locked')
        self.assertEqual(delete_response.status_code, 302)
        payment.refresh_from_db()
        self.assertEqual(payment.amount, Decimal('10'))
        self.assertTrue(BranchDailySummary.objects.filter(pk=summary.pk).exists())
        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())

    def test_edit_cannot_move_a_transaction_into_a_reviewed_day(self):
        BranchDailySummary.objects.create(
            branch=self.external_branch, business_date=self.today,
            opening_balance=Decimal('0'), cash_inflow=Decimal('0'),
            cash_outflow=Decimal('0'), closing_balance=Decimal('0'),
            submitted_by=self.admin, reviewed_by=self.admin,
            reviewed_at=timezone.now(),
        )
        entry = BranchDailyTransaction.objects.create(
            branch=self.external_branch,
            business_date=self.today - timezone.timedelta(days=1),
            direction='inflow', category='service_receipt',
            description='Movable entry', account='cash',
            amount=Decimal('10'), entered_by=self.admin,
        )

        response = self.client.post(
            reverse(
                'documents:ledger_transaction_edit',
                args=['daily_entry', entry.pk],
            ),
            {
                'branch': self.external_branch.pk,
                'business_date': self.today.isoformat(),
                'direction': 'inflow',
                'category': 'service_receipt',
                'description': 'Attempted move',
                'account': 'cash',
                'amount': '10',
                'reference': '',
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'destination branch day has been reviewed')
        entry.refresh_from_db()
        self.assertEqual(entry.business_date, self.today - timezone.timedelta(days=1))
