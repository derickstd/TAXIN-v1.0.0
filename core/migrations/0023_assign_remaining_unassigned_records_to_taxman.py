from django.db import migrations


def _company_id_for_user(user):
    if not user:
        return None
    return user.company_id or (
        user.branch.company_id if user.branch_id else None
    )


def _company_id_for_record(record, related_records=()):
    for related in related_records:
        if not related:
            continue
        company_id = getattr(related, 'company_id', None)
        if not company_id and getattr(related, 'branch_id', None):
            company_id = related.branch.company_id
        if company_id:
            return company_id
    return None


def _taxman_branch_id(Branch, company_id, branches_by_company):
    if not company_id:
        return None
    if company_id not in branches_by_company:
        branches_by_company[company_id] = (
            Branch.objects.filter(
                company_id=company_id,
                name__iexact='TAXMAN',
            ).values_list('pk', flat=True).first()
        )
    return branches_by_company[company_id]


def _assign_missing(Branch, model, records, company_for_record, branches_by_company):
    for record in records.iterator():
        branch_id = _taxman_branch_id(
            Branch,
            company_for_record(record),
            branches_by_company,
        )
        if branch_id:
            model.objects.filter(pk=record.pk, branch__isnull=True).update(
                branch_id=branch_id,
            )


def assign_remaining_unassigned_records(apps, schema_editor):
    Branch = apps.get_model('core', 'Branch')
    Company = apps.get_model('core', 'Company')
    User = apps.get_model('core', 'User')
    Client = apps.get_model('clients', 'Client')
    JobCard = apps.get_model('services', 'JobCard')
    Invoice = apps.get_model('billing', 'Invoice')
    Payment = apps.get_model('billing', 'Payment')
    OtherIncome = apps.get_model('billing', 'OtherIncome')
    Expense = apps.get_model('expenses', 'Expense')
    branches_by_company = {}

    company_ids = list(Company.objects.values_list('pk', flat=True))
    sole_company_id = company_ids[0] if len(company_ids) == 1 else None

    def company_for_record(record, related_records=(), users=()):
        company_id = _company_id_for_record(record, related_records)
        if company_id:
            return company_id
        for user in users:
            company_id = _company_id_for_user(user)
            if company_id:
                return company_id
        return sole_company_id

    _assign_missing(
        Branch,
        User,
        User.objects.filter(branch__isnull=True),
        lambda user: sole_company_id,
        branches_by_company,
    )

    _assign_missing(
        Branch,
        Client,
        Client.objects.filter(branch__isnull=True).select_related(
            'created_by__company',
            'created_by__branch',
            'assigned_officer__company',
            'assigned_officer__branch',
        ),
        lambda client: company_for_record(
            client,
            users=(client.created_by, client.assigned_officer),
        ),
        branches_by_company,
    )

    _assign_missing(
        Branch,
        JobCard,
        JobCard.objects.filter(branch__isnull=True).select_related(
            'client__branch',
            'client__created_by__company',
            'client__created_by__branch',
            'client__assigned_officer__company',
            'client__assigned_officer__branch',
            'created_by__company',
            'created_by__branch',
            'assigned_to__company',
            'assigned_to__branch',
        ),
        lambda job: company_for_record(
            job,
            related_records=(job.client,),
            users=(
                job.client.created_by,
                job.client.assigned_officer,
                job.created_by,
                job.assigned_to,
            ),
        ),
        branches_by_company,
    )

    _assign_missing(
        Branch,
        Invoice,
        Invoice.objects.filter(branch__isnull=True).select_related(
            'job_card__branch',
            'client__branch',
            'created_by__company',
            'created_by__branch',
        ),
        lambda invoice: company_for_record(
            invoice,
            related_records=(invoice.job_card, invoice.client),
            users=(invoice.created_by,),
        ),
        branches_by_company,
    )

    _assign_missing(
        Branch,
        Payment,
        Payment.objects.filter(branch__isnull=True).select_related(
            'invoice__branch',
            'client__branch',
            'received_by__company',
            'received_by__branch',
        ),
        lambda payment: company_for_record(
            payment,
            related_records=(payment.invoice, payment.client),
            users=(payment.received_by,),
        ),
        branches_by_company,
    )

    _assign_missing(
        Branch,
        OtherIncome,
        OtherIncome.objects.filter(branch__isnull=True).select_related(
            'recorded_by__company',
            'recorded_by__branch',
        ),
        lambda income: company_for_record(
            income,
            users=(income.recorded_by,),
        ),
        branches_by_company,
    )

    _assign_missing(
        Branch,
        Expense,
        Expense.objects.filter(branch__isnull=True).select_related(
            'job_card__branch',
            'client__branch',
            'paid_by__company',
            'paid_by__branch',
            'created_by__company',
            'created_by__branch',
            'employee__company',
            'employee__branch',
        ),
        lambda expense: company_for_record(
            expense,
            related_records=(expense.job_card, expense.client),
            users=(
                expense.paid_by,
                expense.created_by,
                expense.employee,
            ),
        ),
        branches_by_company,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0016_branchdailytransaction_source_expense_and_more'),
        ('core', '0022_assign_unassigned_clients_and_jobs_to_taxman'),
        ('expenses', '0013_seed_default_expense_categories'),
    ]

    operations = [
        migrations.RunPython(
            assign_remaining_unassigned_records,
            migrations.RunPython.noop,
        ),
    ]
