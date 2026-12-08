from django.db import migrations


DEFAULT_CATEGORIES = (
    'Office Rent',
    'Utilities (Electricity/Water)',
    'Internet & Data',
    'Staff Salaries',
    'Staff Transport/Fuel',
    'URA Facilitation',
    'Client Transport',
    'Professional Subscriptions',
    'Printing & Stationery',
    'Bank Charges',
    'Mobile Money Charges',
    'Equipment & Software',
    'Marketing & Advertising',
    'Staff Training & CPD',
    'Meals & Entertainment (Client)',
    'Airtime & Communication',
    'Miscellaneous / Other',
    'Drawing',
)


def seed_default_categories(apps, schema_editor):
    ExpenseCategory = apps.get_model('expenses', 'ExpenseCategory')
    database = schema_editor.connection.alias

    for name in DEFAULT_CATEGORIES:
        categories = ExpenseCategory.objects.using(database)
        if not categories.filter(name__iexact=name).exists():
            description = (
                'Owner withdrawals and drawings' if name == 'Drawing' else ''
            )
            categories.create(name=name, description=description)


class Migration(migrations.Migration):

    dependencies = [
        ('expenses', '0012_alter_expense_paid_by'),
    ]

    operations = [
        migrations.RunPython(
            seed_default_categories,
            migrations.RunPython.noop,
        ),
    ]
