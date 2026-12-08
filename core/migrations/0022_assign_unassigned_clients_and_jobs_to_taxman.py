from django.db import migrations


def _company_id_for_user(user):
    if not user:
        return None
    return user.company_id or (
        user.branch.company_id if user.branch_id else None
    )


def _taxman_branch_id(Branch, company_id, branches_by_company):
    if not company_id:
        return None
    if company_id not in branches_by_company:
        branches_by_company[company_id] = (
            Branch.objects.filter(
                company_id=company_id, name__iexact='TAXMAN',
            ).values_list('pk', flat=True).first()
        )
    return branches_by_company[company_id]


def _assign_missing_branches(Branch, model, records, company_for_record, cache):
    for record in records.iterator():
        branch_id = _taxman_branch_id(
            Branch, company_for_record(record), cache,
        )
        if branch_id:
            model.objects.filter(pk=record.pk, branch__isnull=True).update(
                branch_id=branch_id,
            )


def assign_unassigned_clients_and_jobs(apps, schema_editor):
    Branch = apps.get_model('core', 'Branch')
    Client = apps.get_model('clients', 'Client')
    JobCard = apps.get_model('services', 'JobCard')
    branches_by_company = {}

    def client_company_id(client):
        for user in (client.created_by, client.assigned_officer):
            company_id = _company_id_for_user(user)
            if company_id:
                return company_id
        return None

    _assign_missing_branches(
        Branch,
        Client,
        Client.objects.filter(branch__isnull=True).select_related(
            'created_by__company', 'created_by__branch',
            'assigned_officer__company', 'assigned_officer__branch',
        ),
        client_company_id,
        branches_by_company,
    )

    def job_company_id(job):
        if job.client_id:
            if job.client.branch_id:
                return job.client.branch.company_id
            company_id = client_company_id(job.client)
            if company_id:
                return company_id
        for user in (job.created_by, job.assigned_to):
            company_id = _company_id_for_user(user)
            if company_id:
                return company_id
        return None

    _assign_missing_branches(
        Branch,
        JobCard,
        JobCard.objects.filter(branch__isnull=True).select_related(
            'client__branch__company',
            'client__created_by__company', 'client__created_by__branch',
            'client__assigned_officer__company',
            'client__assigned_officer__branch',
            'created_by__company', 'created_by__branch',
            'assigned_to__company', 'assigned_to__branch',
        ),
        job_company_id,
        branches_by_company,
    )


class Migration(migrations.Migration):

    dependencies = [
        ('clients', '0006_backfill_client_branches'),
        ('core', '0021_backfill_pre_november_taxman_branches'),
        ('services', '0008_alter_servicetype_category'),
    ]

    operations = [
        migrations.RunPython(
            assign_unassigned_clients_and_jobs,
            migrations.RunPython.noop,
        ),
    ]
