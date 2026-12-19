"""
The rules that tie a loan to its recoveries and repayments (register K2-K8b,
owner 13 Dec 2026). They mirror the rules for an invoice and its payments.

    K2   A Loan Recovered / Loan Repayment names the loan it pays back.
         Money that is not for a particular loan is a Payment Received / Made.
    K3   It can't take more than the loan has left. "Left" counts only
         the repayments that name the loan, pending cheques included, as an
         invoice's room counts only its own payments (sales.utils.invoice_room).
         A loan the person's other money has paid down through the khaata can
         still be repaid by name; the khaata then hands that money back to
         the next debt.
    K4   It can't be dated before its loan, and a loan can't be moved later
         than its first repayment.
    K5   A loan can't be edited below what its repayments have taken.
    K6   Deleting a loan deletes its repayments.
    K7   Changing a loan's person moves its repayments with it.
    K8b  A loan's type can't be changed once something repays it.

A bounced repayment counts nowhere: it paid nothing.
"""
from django.db.models import Q, Sum

from .models import PartyPayment, Transaction

REPAYMENT_TYPES = frozenset(Transaction.LOAN_REPAID_BY.values())
LOAN_TYPES = frozenset(Transaction.LOAN_REPAID_BY)

# What each repayment type's spare money is recorded as instead.
ON_ACCOUNT = {'loan_recovered': 'Payment Received', 'loan_repayment': 'Payment Made'}
REPAYMENT_LABEL = {'loan_recovered': 'recovery', 'loan_repayment': 'repayment'}


def repayments_of(loan, exclude_id=None):
    """The transactions that name this loan, bounced ones left out."""
    rows = (Transaction.objects
            .filter(party_payment__loan=loan)
            .exclude(status='B'))
    if exclude_id is not None:
        rows = rows.exclude(pk=exclude_id)
    return rows


def repaid_on(loan, exclude_id=None):
    """What the repayments naming this loan have taken, pending cheques included."""
    total = repayments_of(loan, exclude_id).aggregate(total=Sum('amount'))['total']
    return int(total or 0)


def loan_room(loan, exclude_id=None):
    """How much more a repayment naming this loan may take. Never negative."""
    return max(int(loan.amount or 0) - repaid_on(loan, exclude_id), 0)


def _day(value):
    return f'{value:%d %b %Y}'


def repayment_error(txn_type, loan, amount, day, exclude_id=None):
    """
    Why a recovery or repayment of `amount` on `day` can't name `loan`, as
    {field: message}, or None. `exclude_id` is the repayment being edited,
    so its own amount does not count against it.
    """
    noun = REPAYMENT_LABEL[txn_type]
    if day is not None and loan.date and day < loan.date:
        return {'date': f"A loan {noun} can't be dated before its loan "
                        f'({_day(loan.date)}).'}
    room = loan_room(loan, exclude_id)
    if amount is not None and amount > room:
        return {'amount': f'This loan can take at most PKR {room:,} more. '
                          f'Record anything beyond it as a {ON_ACCOUNT[txn_type]}.'}
    return None


def loan_edit_error(loan, new_type, new_amount, new_date):
    """
    Why a saved loan can't take these values, as {field: message}, or None.
    Only a loan that something already repays is held back, and only for a
    value that changes, so old data stays editable until it is fixed.
    """
    if loan.type not in LOAN_TYPES:
        return None
    repayments = repayments_of(loan)
    if not repayments.exists():
        return None
    noun = REPAYMENT_LABEL[Transaction.LOAN_REPAID_BY[loan.type]]
    if new_type is not None and new_type != loan.type:
        return {'type': f"This loan has a {noun} on it, so its type can't be "
                        f'changed. Delete the {noun} first.'}
    if new_amount is not None and new_amount != loan.amount:
        taken = repaid_on(loan)
        if new_amount < taken:
            return {'amount': f'PKR {taken:,} has been repaid on this loan, '
                              "so it can't be less than that."}
    if new_date is not None and new_date != loan.date:
        first = repayments.order_by('date').values_list('date', flat=True).first()
        if first and new_date > first:
            return {'date': f"This loan can't be dated after its first {noun} "
                            f'({_day(first)}).'}
    return None


def with_repayments(transactions, business_id):
    """
    A selection to delete, widened to the repayments of any loan in it
    (K6). Only the repayments themselves: a repayment that was one part of a
    payment split across several items leaves the other parts alone.
    """
    loan_ids = [txn.id for txn in transactions if txn.type in LOAN_TYPES]
    if not loan_ids:
        return transactions
    ids = [txn.id for txn in transactions]
    return (Transaction.objects
            .filter(Q(id__in=ids) | Q(party_payment__loan_id__in=loan_ids),
                    business_id=business_id)
            .select_related('sales_receipt', 'purchase_receipt', 'expense'))


def move_repayments(loan, person):
    """
    Point every repayment of this loan at `person` (K7). Saved one by one, so
    the audit log records each move.
    """
    for row in PartyPayment.objects.filter(loan=loan).exclude(person=person):
        row.person = person
        row.save()
