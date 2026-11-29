from django.conf import settings
from django.db import migrations


def configure_existing_employee_pay(apps, schema_editor):
    database = schema_editor.connection.alias
    user_app, user_model_name = settings.AUTH_USER_MODEL.split('.')
    User = apps.get_model(user_app, user_model_name)
    Branch = apps.get_model('core', 'Branch')
    EmployeeCompensation = apps.get_model('expenses', 'EmployeeCompensation')

    def assign_branch(employee, branch_name):
        current_branch = None
        if employee.branch_id:
            current_branch = Branch.objects.using(database).filter(
                pk=employee.branch_id,
            ).first()
        company_id = employee.company_id or (
            current_branch.company_id if current_branch else None
        )
        branches = Branch.objects.using(database).filter(
            name__iexact=branch_name,
        )
        if company_id:
            branches = branches.filter(company_id=company_id)
        elif branches.count() != 1:
            raise RuntimeError(
                f'Cannot uniquely identify the {branch_name} branch '
                f'for employee {employee.username}.',
            )
        branch = branches.get()
        employee.company_id = branch.company_id
        employee.branch_id = branch.pk
        employee.save(using=database, update_fields=['company', 'branch'])

    doreen = User.objects.using(database).filter(
        username__iexact='doreen',
    ).first()
    if doreen:
        assign_branch(doreen, 'TAXMAN')
        EmployeeCompensation.objects.using(database).update_or_create(
            employee_id=doreen.pk,
            defaults={
                'salary_mode': 'standard',
                'salary_amount': '500000.00',
            },
        )

    joy = User.objects.using(database).filter(
        username__iexact='joy',
    ).first()
    if joy:
        assign_branch(joy, 'PRIME FOCUS')
        EmployeeCompensation.objects.using(database).update_or_create(
            employee_id=joy.pk,
            defaults={
                'salary_mode': 'percentage',
                'salary_percentage': '31.25',
                'percentage_basis': 'total_inflow',
            },
        )


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0021_backfill_pre_november_taxman_branches'),
        ('expenses', '0007_alter_expense_category'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(configure_existing_employee_pay),
    ]
