from django.conf import settings
from django.db import migrations


EMPLOYEE_PAY = {
    'doreen': {
        'branch_name': 'TAXMAN',
        'terms': {
            'salary_mode': 'standard',
            'salary_amount': '500000.00',
            'salary_percentage': '0.00',
            'percentage_basis': 'net_cash',
            'allowance_amount': '0.00',
        },
    },
    'joy': {
        'branch_name': 'PRIME FOCUS',
        'terms': {
            'salary_mode': 'percentage',
            'salary_amount': '0.00',
            'salary_percentage': '31.25',
            'percentage_basis': 'total_inflow',
            'allowance_amount': '0.00',
        },
    },
}


def _find_employee(users, username, full_name):
    employee = users.filter(username__iexact=username).first()
    if employee:
        return employee

    first_name, last_name = full_name
    matches = users.filter(
        first_name__iexact=first_name,
        last_name__iexact=last_name,
    )
    if matches.count() > 1:
        raise RuntimeError(
            f'Multiple users match the configured employee {full_name!r}; '
            'set a unique username before migrating.',
        )
    return matches.first()


def seed_existing_employee_pay_profiles(apps, schema_editor):
    database = schema_editor.connection.alias
    user_app, user_model = settings.AUTH_USER_MODEL.split('.')
    User = apps.get_model(user_app, user_model)
    Branch = apps.get_model('core', 'Branch')
    Compensation = apps.get_model('expenses', 'EmployeeCompensation')
    BranchTerms = apps.get_model('expenses', 'EmployeeBranchPayTerms')

    for username, profile in EMPLOYEE_PAY.items():
        full_name = (
            ('ASASIIRA', 'DOREEN')
            if username == 'doreen'
            else ('JOY', 'EMPLOYEE')
        )
        employee = _find_employee(
            User.objects.using(database), username, full_name,
        )
        if not employee:
            continue

        company_id = employee.company_id
        if not company_id and employee.branch_id:
            company_id = (
                Branch.objects.using(database)
                .filter(pk=employee.branch_id)
                .values_list('company_id', flat=True)
                .first()
            )
        branches = Branch.objects.using(database).filter(
            name__iexact=profile['branch_name'],
        )
        if company_id:
            branches = branches.filter(company_id=company_id)
        if branches.count() != 1:
            raise RuntimeError(
                f'Cannot uniquely identify {profile["branch_name"]} for '
                f'employee {employee.username}.',
            )
        branch = branches.get()

        if not employee.company_id:
            employee.company_id = branch.company_id
            employee.save(using=database, update_fields=['company'])

        compensation, _ = Compensation.objects.using(database).get_or_create(
            employee_id=employee.pk,
            defaults=profile['terms'],
        )
        BranchTerms.objects.using(database).get_or_create(
            employee_id=employee.pk,
            branch_id=branch.pk,
            defaults={
                'salary_mode': compensation.salary_mode,
                'salary_amount': compensation.salary_amount,
                'salary_percentage': compensation.salary_percentage,
                'percentage_basis': compensation.percentage_basis,
                'allowance_amount': compensation.allowance_amount,
            },
        )


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0009_employeebranchpayterms_employeeservicecommissionrate_and_more'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(
            seed_existing_employee_pay_profiles,
            migrations.RunPython.noop,
        ),
    ]
