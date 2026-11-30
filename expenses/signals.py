"""Signals for automatic expense approval."""

from django.db.models.signals import post_save
from django.dispatch import receiver
from .models import Expense
from .utils import should_require_approval


@receiver(post_save, sender=Expense)
def auto_approve_expense_on_submit(sender, instance, created, update_fields, **kwargs):
    """
    Auto-approve expenses when submitted if they don't require approval.
    """
    # Only process if status was changed to 'submitted'
    if update_fields is None or 'status' in update_fields:
        if instance.status == 'submitted' and not should_require_approval(instance):
            # Auto-approve by updating status
            Expense.objects.filter(pk=instance.pk).update(status='approved')


@receiver(post_save, sender=Expense)
def sync_external_branch_expense(sender, instance, **kwargs):
    from billing.models import BranchDailyTransaction

    linked_entry = BranchDailyTransaction.objects.filter(
        source_expense=instance,
    )
    if (
        not instance.branch_id
        or not instance.branch.external_reporting
        or instance.payment_method == 'credit'
        or instance.status not in {'submitted', 'approved', 'reimbursed'}
    ):
        linked_entry.delete()
        return

    account_by_method = {
        'cash': 'cash',
        'petty_cash': 'petty_cash',
        'mobile_money': 'mobile_money',
        'bank_transfer': 'bank_transfer',
    }
    category_name = (
        instance.display_category if instance.employee_id
        else instance.category.name if instance.category_id
        else 'Expense'
    )
    description = f'{category_name}: {instance.description}'
    if instance.supplier:
        description += f' — {instance.supplier}'
    if instance.reference:
        description += f' (Ref: {instance.reference})'

    BranchDailyTransaction.objects.update_or_create(
        source_expense=instance,
        defaults={
            'branch': instance.branch,
            'business_date': instance.expense_date,
            'direction': 'outflow',
            'category': 'operating_expense',
            'expense_category': (
                None if instance.employee_id else instance.category
            ),
            'employee': instance.employee,
            'job_card': instance.job_card,
            'compensation_type': instance.compensation_type,
            'description': description[:255],
            'account': account_by_method[instance.payment_method],
            'amount': instance.amount,
            'reference': f'EXP-{instance.pk}',
            'entered_by_id': (
                instance.created_by_id
                or instance.paid_by_id
                or instance.approved_by_id
            ),
        },
    )
