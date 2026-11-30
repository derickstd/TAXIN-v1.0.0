from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Prefetch, Q

from core.branch_access import accessible_branches, scope_queryset
from core.branch_reporting import branch_cash_summary
from core.models import User
from billing.models import BranchDailyTransaction
from services.models import JobCard, JobCardLineItem

from .models import (
    EmployeeBranchPayTerms, EmployeeCompensation,
    EmployeeServiceCommissionRate, Expense, ExpenseCreditPayment,
)


ZERO = Decimal('0')


def payroll_employee_queryset(user, branch=None):
    employees = User.objects.filter(is_active=True)
    if branch:
        if not accessible_branches(user).filter(pk=branch.pk).exists():
            return employees.none()
        if user.is_superuser:
            return employees.filter(company_id=branch.company_id)
        if not user.company_id or branch.company_id != user.company_id:
            return employees.none()
        employees = employees.filter(company_id=user.company_id)
        if user.role == 'manager':
            return employees.filter(
                Q(branch_id=branch.pk)
                | Q(branch_pay_terms__branch_id=branch.pk)
                | Q(compensation_config__isnull=False),
            ).distinct()
        return employees

    if not user.is_superuser:
        if not user.company_id:
            return employees.none()
        employees = employees.filter(company_id=user.company_id)
        if user.role == 'manager':
            employees = employees.filter(branch_id=user.branch_id)
    return scope_queryset(user, employees).distinct()


def employee_payable_amount(
    employee, branch, business_date, compensation_type, job_card=None,
    exclude_expense_id=None, exclude_ledger_transaction_id=None,
):
    if compensation_type not in {'salary', 'allowance', 'commission'}:
        raise ValueError('Choose salary, allowance, or commission.')
    if compensation_type == 'commission':
        return employee_commission_payable(
            employee, branch, job_card,
            exclude_expense_id=exclude_expense_id,
            exclude_ledger_transaction_id=exclude_ledger_transaction_id,
        )

    terms = None
    if branch:
        terms = EmployeeBranchPayTerms.objects.filter(
            employee=employee, branch=branch,
        ).first()
    try:
        compensation = terms or employee.compensation_config
    except EmployeeCompensation.DoesNotExist:
        return ZERO

    if compensation_type == 'allowance':
        return compensation.allowance_amount
    if compensation.salary_mode == 'standard':
        return compensation.salary_amount
    if not branch:
        raise ValueError(
            'Select a branch before calculating percentage-based salary.',
        )

    period_start = date(business_date.year, business_date.month, 1)
    totals = branch_cash_summary(branch, period_start, business_date)
    basis_field = {
        'net_cash': 'closing_cash',
        'total_inflow': 'inflow',
        'operating_profit': 'operating_profit',
    }[compensation.percentage_basis]
    basis_amount = max(totals[basis_field], ZERO)
    return (
        basis_amount * compensation.salary_percentage / Decimal('100')
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def employee_commission_payable(
    employee, branch, job_card, *, exclude_expense_id=None,
    exclude_ledger_transaction_id=None,
):
    earned = employee_commission_earned(employee, branch, job_card)
    if not earned:
        return ZERO

    recorded_expenses = Expense.objects.filter(
        employee=employee,
        branch=branch,
        job_card=job_card,
        compensation_type='commission',
        status__in=['submitted', 'approved', 'reimbursed'],
        branch_daily_entry__isnull=True,
    ).exclude(payment_method='credit')
    if exclude_expense_id:
        recorded_expenses = recorded_expenses.exclude(pk=exclude_expense_id)
    paid_expenses = sum(
        recorded_expenses.values_list('amount', flat=True), ZERO,
    )
    credit_payments = ExpenseCreditPayment.objects.filter(
        expense__employee=employee,
        expense__branch=branch,
        expense__job_card=job_card,
        expense__compensation_type='commission',
        expense__status__in=['submitted', 'approved', 'reimbursed'],
    )
    paid_credit_expenses = sum(
        credit_payments.values_list('amount', flat=True), ZERO,
    )
    recorded_ledger = BranchDailyTransaction.objects.filter(
        employee=employee,
        branch=branch,
        job_card=job_card,
        compensation_type='commission',
    )
    if exclude_ledger_transaction_id:
        recorded_ledger = recorded_ledger.exclude(
            pk=exclude_ledger_transaction_id,
        )
    paid_ledger = sum(
        recorded_ledger.values_list('amount', flat=True), ZERO,
    )
    return max(
        earned - paid_expenses - paid_credit_expenses - paid_ledger, ZERO,
    ).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP,
    )


def employee_commission_earned(employee, branch, job_card, *, rates=None):
    if not branch:
        raise ValueError('Select a branch before calculating commission.')
    if not job_card:
        raise ValueError('Select a job card to calculate commission.')
    if job_card.assigned_to_id != employee.pk:
        raise ValueError('The selected job card is not assigned to this employee.')
    if job_card.branch_id and job_card.branch_id != branch.pk:
        raise ValueError('The selected job card belongs to a different branch.')

    task_items = getattr(job_card, 'handled_paid_items', None)
    if task_items is None:
        task_items = list(
            job_card.line_items.filter(status='handled_paid')
            .select_related('service_type').order_by('pk'),
        )
    if not task_items:
        return ZERO
    if any(not item.service_type_id for item in task_items):
        raise ValueError(
            'Every handled and paid task needs a service type for commission.',
        )

    if rates is None:
        rates = {
            rate.service_type_id: rate
            for rate in EmployeeServiceCommissionRate.objects.filter(
                employee=employee,
                branch=branch,
                service_type_id__in={
                    item.service_type_id for item in task_items
                },
            )
        }
    earned = ZERO
    for item in task_items:
        rate = rates.get(item.service_type_id)
        if rate is None:
            raise ValueError(
                f'No commission rate is configured for '
                f'{item.get_description()} at {branch.name}.',
            )
        if not rate.is_active:
            continue
        if rate.rate_mode == 'fixed':
            task_commission = rate.rate
        else:
            task_commission = (
                item.negotiated_price * rate.rate / Decimal('100')
            )
        earned += task_commission.quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP,
        )
    return earned


def employee_pay_estimates(user, employees, as_of):
    employees = list(employees)
    branches = list(accessible_branches(user).order_by('name'))
    if not employees or not branches:
        return []

    employee_by_id = {employee.pk: employee for employee in employees}
    branch_by_id = {branch.pk: branch for branch in branches}
    branch_ids = set(branch_by_id)
    terms = list(
        EmployeeBranchPayTerms.objects.filter(
            employee__in=employees, branch__in=branches,
        ).select_related('branch'),
    )
    rates = list(
        EmployeeServiceCommissionRate.objects.filter(
            employee__in=employees, branch__in=branches,
        ).select_related('branch', 'service_type'),
    )
    rates_by_employee_branch = defaultdict(dict)
    candidate_keys = set()
    for terms_row in terms:
        candidate_keys.add((terms_row.employee_id, terms_row.branch_id))
    for rate in rates:
        candidate_keys.add((rate.employee_id, rate.branch_id))
        rates_by_employee_branch[
            (rate.employee_id, rate.branch_id)
        ][rate.service_type_id] = rate

    base_config_employee_ids = set(
        EmployeeCompensation.objects.filter(
            employee__in=employees,
        ).values_list('employee_id', flat=True),
    )
    for employee in employees:
        if (
            employee.pk in base_config_employee_ids
            and employee.branch_id in branch_ids
        ):
            candidate_keys.add((employee.pk, employee.branch_id))

    handled_paid_items = JobCardLineItem.objects.filter(
        status='handled_paid',
    ).select_related('service_type').order_by('pk')
    job_cards = list(
        JobCard.objects.filter(
            assigned_to__in=employees,
            branch__in=branches,
            line_items__status='handled_paid',
        ).distinct().select_related('branch', 'assigned_to').prefetch_related(
            Prefetch(
                'line_items',
                queryset=handled_paid_items,
                to_attr='handled_paid_items',
            ),
        ),
    )
    job_cards_by_employee_branch = defaultdict(list)
    for job_card in job_cards:
        key = (job_card.assigned_to_id, job_card.branch_id)
        candidate_keys.add(key)
        job_cards_by_employee_branch[key].append(job_card)

    month_start = date(as_of.year, as_of.month, 1)
    recorded_statuses = ['submitted', 'approved', 'reimbursed']
    salary_recorded = defaultdict(lambda: ZERO)
    salary_expenses = Expense.objects.filter(
        employee__in=employees,
        branch__in=branches,
        compensation_type='salary',
        status__in=recorded_statuses,
        expense_date__range=(month_start, as_of),
        branch_daily_entry__isnull=True,
    ).exclude(payment_method='credit')
    for employee_id, branch_id, amount in salary_expenses.values_list(
        'employee_id', 'branch_id', 'amount',
    ):
        salary_recorded[(employee_id, branch_id)] += amount
        candidate_keys.add((employee_id, branch_id))
    salary_credit_expenses = Expense.objects.filter(
        employee__in=employees,
        branch__in=branches,
        compensation_type='salary',
        payment_method='credit',
        status__in=recorded_statuses,
        expense_date__range=(month_start, as_of),
    )
    for employee_id, branch_id in salary_credit_expenses.values_list(
        'employee_id', 'branch_id',
    ).distinct():
        candidate_keys.add((employee_id, branch_id))
    salary_credit_payments = ExpenseCreditPayment.objects.filter(
        expense__employee__in=employees,
        expense__branch__in=branches,
        expense__compensation_type='salary',
        expense__status__in=recorded_statuses,
        payment_date__range=(month_start, as_of),
    )
    for employee_id, branch_id, amount in salary_credit_payments.values_list(
        'expense__employee_id', 'expense__branch_id', 'amount',
    ):
        salary_recorded[(employee_id, branch_id)] += amount
        candidate_keys.add((employee_id, branch_id))
    salary_ledger = BranchDailyTransaction.objects.filter(
        employee__in=employees,
        branch__in=branches,
        compensation_type='salary',
        business_date__range=(month_start, as_of),
    )
    for employee_id, branch_id, amount in salary_ledger.values_list(
        'employee_id', 'branch_id', 'amount',
    ):
        salary_recorded[(employee_id, branch_id)] += amount
        candidate_keys.add((employee_id, branch_id))

    commission_recorded = defaultdict(lambda: ZERO)
    job_card_ids = [job_card.pk for job_card in job_cards]
    if job_card_ids:
        commission_expenses = Expense.objects.filter(
            employee__in=employees,
            branch__in=branches,
            job_card_id__in=job_card_ids,
            compensation_type='commission',
            status__in=recorded_statuses,
            branch_daily_entry__isnull=True,
        ).exclude(payment_method='credit')
        for employee_id, branch_id, amount in commission_expenses.values_list(
            'employee_id', 'branch_id', 'amount',
        ):
            commission_recorded[(employee_id, branch_id)] += amount
        commission_ledger = BranchDailyTransaction.objects.filter(
            employee__in=employees,
            branch__in=branches,
            job_card_id__in=job_card_ids,
            compensation_type='commission',
        )
        for employee_id, branch_id, amount in commission_ledger.values_list(
            'employee_id', 'branch_id', 'amount',
        ):
            commission_recorded[(employee_id, branch_id)] += amount
        commission_credit_payments = ExpenseCreditPayment.objects.filter(
            expense__employee__in=employees,
            expense__branch__in=branches,
            expense__job_card_id__in=job_card_ids,
            expense__compensation_type='commission',
            expense__status__in=recorded_statuses,
        )
        for employee_id, branch_id, amount in commission_credit_payments.values_list(
            'expense__employee_id', 'expense__branch_id', 'amount',
        ):
            commission_recorded[(employee_id, branch_id)] += amount

    commission_estimated = defaultdict(lambda: ZERO)
    commission_errors = {}
    for key, employee_jobs in job_cards_by_employee_branch.items():
        employee = employee_by_id[key[0]]
        branch = branch_by_id[key[1]]
        job_rates = rates_by_employee_branch[key]
        for job_card in employee_jobs:
            try:
                commission_estimated[key] += employee_commission_earned(
                    employee, branch, job_card, rates=job_rates,
                )
            except ValueError as exc:
                commission_errors[key] = str(exc)

    estimates = []
    for employee_id, branch_id in candidate_keys:
        employee = employee_by_id.get(employee_id)
        branch = branch_by_id.get(branch_id)
        if not employee or not branch:
            continue
        key = (employee_id, branch_id)
        salary_estimate = employee_payable_amount(
            employee, branch, as_of, 'salary',
        )
        commission_error = commission_errors.get(key, '')
        commission_estimate = (
            None if commission_error else commission_estimated[key]
        )
        estimates.append({
            'employee': employee,
            'branch': branch,
            'salary_estimate': salary_estimate,
            'salary_recorded': salary_recorded[key],
            'salary_balance': max(
                salary_estimate - salary_recorded[key], ZERO,
            ),
            'commission_estimate': commission_estimate,
            'commission_recorded': commission_recorded[key],
            'commission_balance': (
                None if commission_error else max(
                    commission_estimated[key] - commission_recorded[key],
                    ZERO,
                )
            ),
            'commission_error': commission_error,
        })
    estimates.sort(
        key=lambda item: (
            item['employee'].first_name,
            item['employee'].last_name,
            item['employee'].username,
            item['branch'].name,
        ),
    )
    return estimates
