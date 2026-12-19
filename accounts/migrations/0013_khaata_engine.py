"""
Khaata engine plan, steps 4 and 5 (R2, R3).

1. PartyOpeningBalance.kind becomes pool_side: the side whose debts an
   opening nets against. One to one: customer -> receivable,
   supplier -> payable, so every existing opening counts exactly as before.
2. The two on-account payment codes become the person payments:
   customer_receipt -> payment_received, supplier_payment -> payment_made.
   Only the type column moves; amounts, dates, accounts, people and links
   stay as they are.

Both are bulk updates: no save signal runs and no audit rows are written
(owner, 12 Dec). Both map back one to one, so the migration reverses
exactly.
"""
from django.db import migrations, models

POOL_SIDE = {'customer': 'receivable', 'supplier': 'payable'}
RENAMED = {'customer_receipt': 'payment_received', 'supplier_payment': 'payment_made'}


def _move(apps, sides, codes):
    Opening = apps.get_model('accounts', 'PartyOpeningBalance')
    Transaction = apps.get_model('accounts', 'Transaction')
    for old, new in sides.items():
        Opening.objects.filter(pool_side=old).update(pool_side=new)
    for old, new in codes.items():
        Transaction.objects.filter(type=old).update(type=new)


def forwards(apps, schema_editor):
    _move(apps, POOL_SIDE, RENAMED)


def backwards(apps, schema_editor):
    _move(apps, {new: old for old, new in POOL_SIDE.items()},
          {new: old for old, new in RENAMED.items()})


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0012_opening_balance_person_required'),
    ]

    operations = [
        migrations.RenameField(
            model_name='partyopeningbalance',
            old_name='kind',
            new_name='pool_side',
        ),
        migrations.RunPython(forwards, backwards),
        migrations.AlterField(
            model_name='partyopeningbalance',
            name='pool_side',
            field=models.CharField(choices=[('receivable', 'Receivable'), ('payable', 'Payable')], max_length=16),
        ),
        migrations.AlterField(
            model_name='transaction',
            name='type',
            field=models.CharField(choices=[   ('sale_payment', 'Sale Payment'),
    ('payment_received', 'Payment Received'),
    ('purchase_return_refund', 'Purchase Return Refund'),
    ('owner_capital', 'Owner Capital'),
    ('loan_received', 'Loan Received'),
    ('other_income', 'Other Income'),
    ('purchase_payment', 'Purchase Payment'),
    ('payment_made', 'Payment Made'),
    ('sales_return_refund', 'Sales Return Refund'),
    ('expense', 'Expense'),
    ('salary_payment', 'Salary Payment'),
    ('owner_drawings', 'Owner Drawings'),
    ('loan_repayment', 'Loan Repayment'),
    ('other_payment', 'Other Payment'),
    ('transfer', 'Account Transfer'),
    ('cash_adjustment', 'Cash Adjustment'),
    ('customer_credit_note', 'Customer Credit Note'),
    ('customer_debit_note', 'Customer Debit Note'),
    ('supplier_credit_note', 'Supplier Credit Note'),
    ('supplier_debit_note', 'Supplier Debit Note'),
    ('loan_given', 'Loan Given'),
    ('loan_recovered', 'Loan Recovered'),
    ('set_off_receivable', 'Set-off (Receivable)'),
    ('set_off_payable', 'Set-off (Payable)')], max_length=256),
        ),
    ]
