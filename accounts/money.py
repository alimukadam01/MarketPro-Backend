"""
The money KPIs, split by what the money settled (khaata engine plan, R8).

A document payment (a sale or purchase payment) names its invoice, so its type
says what it paid: it is summed by type, with no engine. A loan recovery or
repayment is loan money by its type, in the same way.

A person payment (payment_received, payment_made) names nothing. The khaata
engine settles it oldest first, and what it settled decides where it counts:

    settled an invoice, the opening balance,
      a debit note or a refund              -> Sales / Purchase money
    settled a loan                          -> Loans
    not settled against anything yet        -> Advances
    brought back the other side's advance, or
      was an advance since brought back     -> Returned

Returned money went out and came back (or the reverse), so it is neither a
sale nor a purchase and no card shows it (owner, 19 Dec 2026).

Totals in and out never move: for each side,

    document payments + person payments + loan money
        == money + loans + advances + returned

The engine runs only for the people with a person payment dated in the
period, over each one's full history, since an allocation depends on
everything before it. Nothing is stored: a backdated invoice can move money
from Advances to Sales in a past period, as balances and aging already shift.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from django.db.models import Q, Sum

from root.models import Supplier

from .khaata.sources import source_named, sources_on
from .khaata.types import PAYABLE, PERSON_PAYMENT, RECEIVABLE, TYPES
from .models import PartyPayment, Transaction
from .settlement import settle


# The debts a loan puts on the khaata.
LOAN_DEBTS = set(Transaction.LOAN_REPAID_BY)


def document_payment_types(side):
    """The types that pay one named document on this side ('sale_payment')."""
    return [source.document_payment for source in sources_on(side)]


def loan_money_types(side):
    """The type that pays a loan back on this side ('loan_recovered')."""
    return [kind for kind in Transaction.LOAN_REPAID_BY.values()
            if TYPES[kind].side == side]


@dataclass
class PersonPaymentSplit:
    """One side's person payments in a period, split by what they settled."""
    side: str
    money: float = 0.0       # settled documents, openings, debit notes, refunds
    loans: float = 0.0       # settled loans
    advances: float = 0.0    # not settled against anything yet
    returned: float = 0.0    # paid back an advance, or an advance paid back
    # (date, created_at, money) per payment, for the trend charts.
    rows: list = field(default_factory=list)


def _in_period(day, date_from, date_to):
    if day is None:
        return False
    return (date_from is None or day >= date_from) and (date_to is None or day <= date_to)


def split_person_payments(business_id, side, date_from=None, date_to=None):
    """
    Split the side's person payments dated in the period by what the khaata
    settled them against. One engine pass for the people who paid or were
    paid in the period.
    """
    split = PersonPaymentSplit(side)
    payments = Transaction.objects.filter(
        business_id=business_id, type=PERSON_PAYMENT[side]).cleared()
    if date_from:
        payments = payments.filter(date__gte=date_from)
    if date_to:
        payments = payments.filter(date__lte=date_to)

    # A person payment always names its person. One that somehow names
    # nobody has settled nothing, so it is an advance: the totals in and out
    # still add up.
    split.advances = float(payments.filter(
        Q(party_payment__isnull=True) | Q(party_payment__person__isnull=True),
    ).aggregate(total=Sum('amount'))['total'] or 0)

    person_ids = set(
        PartyPayment.objects
        .filter(transaction__in=payments, person__isnull=False)
        .values_list('person_id', flat=True))
    if not person_ids:
        split.advances = round(split.advances, 2)
        return split

    for settlement in settle(business_id, side, person_ids).values():
        used = defaultdict(lambda: [0.0, 0.0, 0.0])   # credit -> [money, loans, returned]
        for credit, debt, applied in settlement.matches:
            if credit.kind == 'payment':
                used[id(credit)][1 if debt.kind in LOAN_DEBTS
                                 else 2 if debt.kind == 'payback' else 0] += applied

        for credit in settlement.credits:
            if credit.kind != 'payment' or not _in_period(credit.date, date_from, date_to):
                continue
            money, loans, returned = used[id(credit)]
            split.money += money
            split.loans += loans
            split.advances += credit.remaining
            split.returned += returned + settlement.paid_back.get(credit.id, 0)
            created = datetime.fromisoformat(credit.seq) if credit.seq else None
            split.rows.append((credit.date, created, money))

    split.money = round(split.money, 2)
    split.loans = round(split.loans, 2)
    split.advances = round(split.advances, 2)
    split.returned = round(split.returned, 2)
    return split


@dataclass
class SideMoney:
    """
    One side's money in a period: Sales money on the receivable side
    (money in), Purchase money on the payable side (money out).
    """
    side: str
    money: float          # document payments + person payments that settled documents
    advances: float       # person payments not settled yet
    loans: float          # loan money by type + person payments that settled loans
    returned: float       # advances paid back, either way
    split: PersonPaymentSplit

    def as_dict(self):
        return {'money': round(self.money), 'advances': round(self.advances),
                'loans': round(self.loans)}


def side_money(business_id, side, date_from=None, date_to=None):
    """Sales (receivable) or Purchase (payable) money, advances and loans."""
    by_type = Transaction.objects.money_for_types
    split = split_person_payments(business_id, side, date_from, date_to)
    return SideMoney(
        side=side,
        money=by_type(business_id, document_payment_types(side), date_from, date_to) + split.money,
        advances=split.advances,
        loans=by_type(business_id, loan_money_types(side), date_from, date_to) + split.loans,
        returned=split.returned,
        split=split,
    )


def sales_money(business_id, date_from=None, date_to=None):
    return side_money(business_id, RECEIVABLE, date_from, date_to)


def purchase_money(business_id, date_from=None, date_to=None):
    return side_money(business_id, PAYABLE, date_from, date_to)


def person_payments_onto(business_id, source_name, document_ids, date_from=None, date_to=None):
    """
    How much of the person payments dated in the period the khaata settled
    onto these documents. Added to the payments that name them, it is what
    was paid on the rows a search or a filter selects.
    """
    source = source_named(source_name)
    wanted = set(document_ids)
    if not wanted:
        return 0.0
    payments = Transaction.objects.filter(
        business_id=business_id, type=PERSON_PAYMENT[source.side]).cleared()
    if date_from:
        payments = payments.filter(date__gte=date_from)
    if date_to:
        payments = payments.filter(date__lte=date_to)
    person_ids = set(
        PartyPayment.objects
        .filter(transaction__in=payments, person__isnull=False)
        .values_list('person_id', flat=True))
    if not person_ids:
        return 0.0
    return round(sum(
        applied
        for settlement in settle(business_id, source.side, person_ids).values()
        for credit, debt, applied in settlement.matches
        if credit.kind == 'payment' and _in_period(credit.date, date_from, date_to)
        and debt.kind == 'invoice' and debt.source == source_name and debt.id in wanted), 2)


def owed_to_suppliers(business_id):
    """
    What is still payable, as of today, to the people with a supplier role
    (active or not), after everything the khaata settled: purchase invoices,
    the opening balance, notes and refunds. Loans stay out, whoever lent them,
    and so does anyone without the role, a customer's advance included
    (owner, 20 Dec 2026). Drafts and cancelled invoices are not debts.
    """
    suppliers = list(Supplier.objects.filter(business_id=business_id)
                     .values_list('person_id', flat=True))
    return round(sum(
        debt.remaining
        for settlement in settle(business_id, PAYABLE, suppliers).values()
        for debt in settlement.debts
        if debt.kind not in LOAN_DEBTS), 2)


def money_trend_rows(business_id, side, date_from=None, date_to=None, moment=False):
    """
    (date, amount) rows of the side's money in the period - or (created_at,
    amount) with moment=True, for today's hours. Document payments one row
    each; a person payment only for the part that settled documents.
    """
    payments = Transaction.objects.filter(
        business_id=business_id, type__in=document_payment_types(side)).cleared()
    if date_from:
        payments = payments.filter(date__gte=date_from)
    if date_to:
        payments = payments.filter(date__lte=date_to)
    rows = list(payments.values_list('created_at' if moment else 'date', 'amount'))

    split = split_person_payments(business_id, side, date_from, date_to)
    for day, created, money in split.rows:
        if money and (created or not moment):
            rows.append((created if moment else day, money))
    return rows
