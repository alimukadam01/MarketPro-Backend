"""
How a person's khaata settles itself (credit-debit-notes plan, section 4;
khaata engine plan).

Every person has one khaata with two sides: Receivable (what they owe the
business) and Payable (what the business owes them). A transaction's TYPE
decides its side (accounts.khaata.types), and each kind of document sits on
one side (accounts.khaata.sources) - not the role it came from. So a side is
settled the same way whatever roles the person holds, or none.

On every read, the money and credit on a side that does NOT name a document
forms one pool, and the pool settles that side's debts: the opening balance
first, always, then everything else oldest-first.

    DEBTS                                    CREDITS (the pool)
      opening balance, if positive             opening balance, if negative
      each document's unpaid part              person payments
        (after its own payments)               credit notes
      debit notes                              document overpayments
      refunds paid out                         recoveries, repayments, set-offs
      loans                                    the other side's advance, by what
      advance paid back (see right)              a person payment brings beyond
                                                 its own dues (_pay_back)

Nothing here is stored. A backdated invoice, a deleted note or a bounced cheque
simply changes what the next read computes - which is the point: the khaata
always reflects oldest-first as of now, and no stored allocation can go stale.

Payments that name a document are NOT pool money. They apply to their own
document first (SettledInvoiceMixin.receipts_paid), and the pool only sees
what they left unpaid. Because a named payment is capped at what the pool has
not covered (invoice_room), re-running both layers gives the same answer
whichever was entered first.

Only cleared money settles anything. A pending cheque reserves room in the
payment pickers (invoice_room, opening_balance_remaining) but is not in the
pool until it clears.

Invariant, asserted by the tests on every fixture:

    sum(remaining debts) - sum(leftover credits) == balance

Kept free of accounts.utils so utils can import this module.
"""
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date as date_cls
from typing import Optional

from django.db.models import F, Q, QuerySet
from django.utils import timezone

from root.utils import local_date
from sales.models import ReturnedItem

from .khaata.sources import SOURCES, source_of, sources_on
from .khaata.types import OTHER_SIDE, PERSON_PAYMENT, SIDES, TYPES, types_where
from .models import OpeningNet, PartyOpeningBalance, PartyPayment, Transaction


# Money compared below this is treated as equal. Invoice totals are floats;
# transaction amounts are whole rupees.
EPSILON = 0.005


def _ids(person_ids):
    """A list of ids, or a queryset of them left lazy so it runs as a subquery."""
    return person_ids if isinstance(person_ids, QuerySet) else list(person_ids)

# The entry kinds that are pool credit from a transaction (person payments
# and credit notes, recoveries, set-offs), as opposed to an opening balance
# or an overpayment.
SETTLING_KINDS = frozenset(spec.kind for spec in TYPES.values()
                           if spec.effect == 'settles')

LABELS = {
    'opening': 'Opening balance',
    'payment': 'On-account payment',
    'credit_note': 'Credit note',
    'debit_note': 'Debit note',
    'refund': 'Refund',
    'overpayment': 'Overpayment',
    'loan_given': 'Loan given',
    'loan_recovered': 'Loan recovered',
    'loan_received': 'Loan received',
    'loan_repayment': 'Loan repaid',
    'set_off': 'Set-off',
    'sales_return': 'Sales return',
    'payback': 'Advance paid back',
}

# Same-day order when working out what a payment pays back, the khaata's own
# (utils.WALK_ORDER): what they stood at, what they took on, payments, then
# notes and refunds.
DAY_ORDER = {'opening': 0, 'invoice': 1, 'loan_given': 1, 'loan_received': 1,
             'credit_note': 3, 'debit_note': 3, 'refund': 3, 'sales_return': 3}


def sales_returns(business_id, person_ids=None):
    """
    The counting sales returns on these people's khaatas (fix plan 6.1), in
    one query: ({invoice_id: value}, [(person_id, Entry)]).

    A return from an invoice pays that invoice first, like a payment that
    names it (owner, 4 Dec), so its value is added to what the invoice has
    been paid; anything past the invoice's total becomes an overpayment
    credit like any other. A return with a customer and no invoice has no
    invoice of its own, so it is pool credit on its return date, as a credit
    note is.
    """
    rows = (ReturnedItem.objects.counting().with_value()
            .filter(business_id=business_id, customer_id__isnull=False))
    if person_ids is not None:
        rows = rows.filter(customer__person_id__in=_ids(person_ids))
    by_invoice, loose = defaultdict(float), []
    for row in rows.values('id', 'customer__person_id', 'invoice_item__sales_invoice_id',
                           'amount', 'return_date', 'created_at'):
        value = float(row['amount'] or 0)
        invoice_id = row['invoice_item__sales_invoice_id']
        if invoice_id is not None:
            by_invoice[invoice_id] += value
        elif value > EPSILON:
            loose.append((row['customer__person_id'], Entry(
                kind='sales_return', id=row['id'], label=LABELS['sales_return'],
                date=local_date(row['return_date']), amount=value, reference=f"Return #{row['id']}",
                seq=row['created_at'].isoformat() if row['created_at'] else '')))
    return by_invoice, loose


def not_a_debt_statuses(invoice_model):
    """Cancelled invoices never happened; drafts are not confirmed yet."""
    return invoice_model.CANCELLED_STATUSES + invoice_model.DRAFT_STATUSES


@dataclass
class Entry:
    """One debt or one credit on the khaata."""
    kind: str                 # opening | invoice | debit_note | refund |
                              # payment | credit_note | overpayment | ...
    id: Optional[int]         # document id or transaction id; None for opening
    label: str                # what a person would call it
    date: Optional[date_cls]
    amount: float             # what it contributes, always positive
    seq: str = ''             # tie-break for same-day entries (created_at)
    reference: Optional[str] = None
    remaining: float = 0.0    # after matching
    leads: bool = False       # the opening balance: always first
    repaid: float = 0.0       # a loan: what repayments naming it paid off
    source: Optional[str] = None  # a document's khaata source ('sales_invoice')

    def __post_init__(self):
        self.amount = round(float(self.amount), 2)
        self.remaining = self.amount

    @property
    def sort_key(self):
        return (0 if self.leads else 1, self.date or date_cls.min, self.seq)

    def as_dict(self):
        return {
            'kind': self.kind,
            'id': self.id,
            'label': self.label,
            'reference': self.reference,
            'date': self.date.isoformat() if self.date else None,
            'amount': round(self.amount),
            'remaining': round(self.remaining),
        }


@dataclass
class Settlement:
    """One side of one person's khaata, settled."""
    side: str
    person_id: int
    debts: list = field(default_factory=list)
    credits: list = field(default_factory=list)
    matches: list = field(default_factory=list)   # (credit, debt, amount)
    # {transaction id: amount}: the part of this side's person payments that
    # paid back the other side's advance (_pay_back).
    paid_back: dict = field(default_factory=dict)
    # (date, amount) of the repayments that name a loan, for what they paid off it.
    loan_repayments: list = field(default_factory=list)

    @property
    def balance(self):
        """What is owed on this side (negative: an advance on it)."""
        return round(sum(d.amount for d in self.debts)
                     - sum(c.amount for c in self.credits), 2)

    @property
    def outstanding(self):
        return round(sum(d.remaining for d in self.debts), 2)

    @property
    def standing_credit(self):
        return round(sum(c.remaining for c in self.credits), 2)

    def _is_document(self, debt, document_id, source):
        return (debt.kind == 'invoice' and debt.id == document_id
                and (source is None or debt.source == source))

    def applied_to_invoice(self, invoice_id, source=None):
        """How much of the pool reached this document."""
        return round(sum(amount for credit, debt, amount in self.matches
                         if self._is_document(debt, invoice_id, source)), 2)

    def settled_by(self, invoice_id, source=None):
        """The credits that settled this document, oldest first."""
        return [
            {**credit.as_dict(), 'applied': round(amount)}
            for credit, debt, amount in self.matches
            if self._is_document(debt, invoice_id, source)
        ]

    def settles(self, transaction_id):
        """What a credit (a note or a person payment) settled."""
        return [
            {**debt.as_dict(), 'applied': round(amount)}
            for credit, debt, amount in self.matches
            if credit.kind in SETTLING_KINDS
            and credit.id == transaction_id
        ] + [
            Entry(kind='payback', id=None, label=LABELS['payback'], date=None,
                  amount=amount).as_dict() | {'remaining': 0, 'applied': round(amount)}
            for paid_id, amount in self.paid_back.items()
            if paid_id == transaction_id
        ]

    def loans_paid(self, date_from=None, date_to=None):
        """
        What was paid off this side's loans in the period: by repayments that
        name one, and by whatever else the khaata settled them with.
        """
        def counts(day):
            return day is not None and (date_from is None or day >= date_from) \
                and (date_to is None or day <= date_to)

        return round(
            sum(amount for day, amount in self.loan_repayments if counts(day))
            + sum(amount for credit, debt, amount in self.matches
                  if debt.kind in Transaction.LOAN_REPAID_BY and counts(credit.date)), 2)

    def loan_status(self, transaction_id):
        """
        A loan's standing (register R18): {'amount', 'repaid', 'remaining',
        'status'} with status 'open', 'part' or 'settled'; None if the loan
        is not on this side.
        """
        for debt in self.debts:
            if debt.id == transaction_id and debt.kind in Transaction.LOAN_REPAID_BY:
                full = round(debt.amount + debt.repaid, 2)
                remaining = round(debt.remaining, 2)
                repaid = round(full - remaining, 2)
                status = ('settled' if remaining <= EPSILON
                          else 'part' if repaid > EPSILON else 'open')
                return {'amount': round(full), 'repaid': round(repaid),
                        'remaining': round(remaining), 'status': status}
        return None

    def opening_remaining(self):
        for debt in self.debts:
            if debt.kind == 'opening':
                return round(debt.remaining, 2)
        return 0.0

    def aging(self, today=None):
        """
        Unsettled value by age. For a side in debt these are its remaining
        debts; for one in advance - listed on the other side - it is its
        unused credit, aged from when it arose.
        """
        today = today or timezone.localdate()
        buckets = {'current': 0.0, 'days_31_60': 0.0, 'days_over_60': 0.0}
        entries = self.debts if self.balance >= 0 else self.credits
        for entry in entries:
            if entry.remaining <= EPSILON:
                continue
            age = (today - (entry.date or today)).days
            if age <= 30:
                buckets['current'] += entry.remaining
            elif age <= 60:
                buckets['days_31_60'] += entry.remaining
            else:
                buckets['days_over_60'] += entry.remaining
        return {key: round(value) for key, value in buckets.items()}


def _match(settlement):
    """Oldest credit against oldest debt, opening balance first."""
    debts = sorted(settlement.debts, key=lambda e: e.sort_key)
    credits = sorted(settlement.credits, key=lambda e: e.sort_key)
    settlement.debts, settlement.credits = debts, credits

    d = c = 0
    while d < len(debts) and c < len(credits):
        debt, credit = debts[d], credits[c]
        if debt.remaining <= EPSILON:
            d += 1
            continue
        if credit.remaining <= EPSILON:
            c += 1
            continue
        applied = round(min(debt.remaining, credit.remaining), 2)
        debt.remaining = round(debt.remaining - applied, 2)
        credit.remaining = round(credit.remaining - applied, 2)
        settlement.matches.append((credit, debt, applied))
    return settlement


def settle(business_id, side, person_ids=None, include_pending=False):
    """
    Settle one side of every person in one business - or only `person_ids`.

    A few queries whatever the number of people (openings, each source's
    documents with their payments, the money rows), grouped in Python.
    Returns {person_id: Settlement}; a person with nothing on this side is
    absent.

    include_pending=True settles the side as it will stand once every pending
    cheque clears: each document is reduced by its pending named cheques too,
    and pending pool cheques join the pool. Pending DEBITS (a refund cheque
    not yet cleared) stay out, so this view can only ever hold back more,
    never offer more. It is for payment pickers (invoice_room) only; anything
    that reports what is owed uses the default.
    """
    found = _collect(business_id, side, person_ids, include_pending)
    payers = _payers(business_id, found, include_pending)
    if payers:
        _pay_back(found, _collect(business_id, OTHER_SIDE[side], payers, include_pending))
    for settlement in found.values():
        _match(settlement)
    return found


def settle_both(business_id, person_ids=None):
    """{side: {person_id: Settlement}}: both sides, each read once."""
    found = {side: _collect(business_id, side, person_ids) for side in SIDES}
    _pay_back(*found.values())
    for settlements in found.values():
        for settlement in settlements.values():
            _match(settlement)
    return found


def _payers(business_id, found, include_pending):
    """The people in `found` with a person payment on either side."""
    if not found:
        return []
    statuses = ('C', 'PEN') if include_pending else ('C',)
    rows = PartyPayment.objects.filter(
        business_id=business_id, transaction__status__in=statuses,
        transaction__type__in=list(PERSON_PAYMENT.values()))
    if len(found) <= 100:
        rows = rows.filter(person_id__in=list(found))
    return [pk for pk in rows.values_list('person_id', flat=True).distinct() if pk in found]


def _pay_back(first, second):
    """
    A person payment belongs to the person, so what it brings beyond its own
    side's dues pays back the advance standing on the other side (owner, 19
    Dec 2026): a supplier overpaid by 4,000 who hands over 5,000 clears the
    4,000 and leaves 1,000 as their credit. It stays one Payment Received.

    `first` and `second` are the two sides' unmatched settlements by person.
    Worked out in date order, like the khaata: a payment pays back only the
    advance that stood when it was made, and money that came in later never
    undoes it. The part that pays back leaves the payment's own pool and is a
    debt on the other side, dated the same day, for the advance to settle.
    Only person payments do this. Two advances from notes or openings stay as
    they are, one on each side (K12a).
    """
    for person_id in first.keys() & second.keys():
        sides = (first[person_id], second[person_id])
        events = [
            ((entry.date or date_cls.min, DAY_ORDER.get(entry.kind, 2), entry.seq), index, entry, sign)
            for index, side in enumerate(sides)
            for entries, sign in ((side.debts, 1), (side.credits, -1))
            for entry in entries
        ]
        events.sort(key=lambda event: event[0])
        balance = [0.0, 0.0]
        for _, index, entry, sign in events:
            other = 1 - index
            if entry.kind == 'payment':
                spare = entry.amount - max(balance[index], 0)
                # Whole rupees, as every transaction is.
                back = math.floor(min(spare, -balance[other]) + EPSILON)
                if back > 0:
                    sides[index].paid_back[entry.id] = back
                    sides[other].debts.append(Entry(
                        kind='payback', id=entry.id, label=LABELS['payback'], date=entry.date,
                        amount=back, reference=entry.reference, seq=entry.seq))
                    entry.amount = entry.remaining = round(entry.amount - back, 2)
                    balance[other] += back
            balance[index] += sign * entry.amount


def paid_back_by(business_id, person_id):
    """{transaction id: (its side, amount paid back)} for one person."""
    found = {side: _collect(business_id, side, [person_id]) for side in SIDES}
    _pay_back(*found.values())
    return {txn_id: (side, amount)
            for side in SIDES
            for settlement in found[side].values()
            for txn_id, amount in settlement.paid_back.items()}


def _collect(business_id, side, person_ids=None, include_pending=False):
    """One side's debts and credits by person, nothing settled yet."""
    result = {}

    def get(person_id):
        if person_id not in result:
            result[person_id] = Settlement(side, person_id)
        return result[person_id]

    _add_openings(business_id, side, get, person_ids)
    for source in sources_on(side):
        _add_documents(business_id, source, get, person_ids, include_pending)
    _add_money_rows(business_id, side, include_pending, get, person_ids)
    return result


def _add_documents(business_id, source, get, person_ids, include_pending):
    """One source's documents onto their people's settlements."""
    Document = source.model
    documents = Document.objects.filter(business_id=business_id)
    if person_ids is not None:
        documents = documents.filter(
            **{f'{source.person_path}__in': _ids(person_ids)})
    documents = (documents.annotate(_person=F(source.person_path))
                 .prefetch_related('payment_receipts__transaction_record'))

    returned, loose_returns = (sales_returns(business_id, person_ids)
                               if source.has_returns else ({}, []))
    excluded = set(not_a_debt_statuses(Document))
    for document in documents:
        if document._person is None:
            continue
        # A draft or cancelled document is not a debt. Money already received
        # against one is still the person's money, though - the balance
        # formula counts every cleared receipt - so it stays as credit.
        billed = 0.0 if document.status in excluded else float(document.total or 0)
        paid = document.receipts_live if include_pending else document.receipts_paid
        # Its returns pay it off after its own payments (fix plan 6.1).
        unpaid = billed - float(paid or 0) - returned.get(document.id, 0.0)
        if abs(unpaid) <= EPSILON:
            continue
        issued = (local_date(document.date_issued)
                  if document.date_issued else timezone.localdate())
        label = document.invoice_number or f'#{document.id}'
        seq = document.created_at.isoformat() if document.created_at else ''
        target = get(document._person)
        if unpaid > 0:
            target.debts.append(Entry(
                kind='invoice', id=document.id, label=label,
                date=issued, amount=unpaid, seq=seq, source=source.name))
        else:
            # Paid more than it came to. The excess is still the person's
            # money, so it settles their next debt.
            target.credits.append(Entry(
                kind='overpayment', id=document.id,
                label=(f"Payment on {label} (not a debt)"
                       if document.status in excluded
                       else f"{LABELS['overpayment']} on {label}"),
                date=issued, amount=-unpaid, seq=seq, source=source.name))

    for person_id, entry in loose_returns:
        get(person_id).credits.append(entry)


def _add_openings(business_id, side, get, person_ids=None):
    """
    The opening balances that net against this side's debts, netted per
    person into one entry that leads: a debt when it comes out positive,
    credit when negative (an advance).
    """
    rows = PartyOpeningBalance.objects.filter(business_id=business_id).on_side(side)
    if person_ids is not None:
        rows = rows.filter(person_id__in=_ids(person_ids))

    grouped = defaultdict(list)
    for row in rows:
        grouped[row.person_id].append(row)
    for person_id, openings in grouped.items():
        net = OpeningNet.of(openings)
        amount = net.amount
        if not amount:
            continue
        entry = Entry(
            kind='opening', id=None, label=LABELS['opening'],
            date=net.as_of_date, amount=abs(amount), leads=True,
            seq=net.created_at.isoformat() if net.created_at else '')
        target = get(person_id)
        (target.debts if amount > 0 else target.credits).append(entry)


def _add_money_rows(business_id, side, include_pending, get, person_ids=None):
    """
    One side's PartyPayment rows (person payments, notes, refunds, loans,
    set-offs) onto their people's settlements.

    A repayment that names its loan applies to that loan first, as a receipt
    applies to its invoice; any part beyond the loan stays on the khaata as
    credit.
    """
    side_types = types_where(side=side)
    credit_types = set(types_where(side=side, effect='settles'))
    counted = Q(transaction__status='C')
    if include_pending:
        counted |= Q(transaction__status='PEN',
                     transaction__type__in=list(credit_types))
    rows = (
        PartyPayment.objects
        .filter(counted, business_id=business_id,
                transaction__type__in=side_types)
        .select_related('transaction')
    )
    if person_ids is not None:
        rows = rows.filter(person_id__in=_ids(person_ids))

    repayment_types = set(Transaction.LOAN_REPAID_BY.values())
    loans, named = {}, defaultdict(list)
    for row in rows:
        key = row.person_id
        txn = row.transaction
        kind = TYPES[txn.type].kind
        entry = Entry(
            kind=kind, id=txn.id, label=LABELS[kind], date=txn.date,
            amount=txn.amount or 0, reference=txn.reference,
            seq=txn.created_at.isoformat() if txn.created_at else '')
        target = get(key)
        if row.loan_id and txn.type in repayment_types:
            named[(key, row.loan_id)].append(entry)
        elif txn.type in credit_types:
            target.credits.append(entry)
        else:
            target.debts.append(entry)
            if txn.type in Transaction.LOAN_REPAID_BY:
                loans[(key, txn.id)] = entry

    for (key, loan_id), repayments in named.items():
        loan = loans.get((key, loan_id))
        if loan is None:
            # The loan is not on this side (deleted, or another side): the
            # money is still theirs, so it joins the pool like any payment.
            get(key).credits.extend(repayments)
            continue
        paid = round(sum(entry.amount for entry in repayments), 2)
        applied = min(paid, loan.amount)
        loan.amount = loan.remaining = round(loan.amount - applied, 2)
        loan.repaid += applied
        left = applied
        for entry in sorted(repayments, key=lambda e: e.sort_key):
            part = min(entry.amount, left)
            if part > EPSILON:
                get(key).loan_repayments.append((entry.date, part))
            left = round(left - part, 2)
        if paid - applied > EPSILON:
            get(key).credits.append(Entry(
                kind='overpayment', id=loan.id,
                label=f"Repaid beyond {LABELS[loan.kind].lower()} {loan.reference or f'#{loan.id}'}",
                date=repayments[-1].date, amount=paid - applied, seq=repayments[-1].seq))


def settle_person(business_id, side, person_id, include_pending=False):
    """One side of one person's khaata. Never None: an empty side settles to nothing."""
    return (settle(business_id, side, [person_id], include_pending=include_pending)
            .get(person_id) or Settlement(side, person_id))


def settle_sides(business_id, person_ids=None):
    """
    {person_id: {'receivable': Settlement | None, 'payable': Settlement | None}}:
    both sides of each person with anything on their khaata.
    """
    sides = defaultdict(lambda: {side: None for side in SIDES})
    for side, found in settle_both(business_id, person_ids).items():
        for person_id, settlement in found.items():
            sides[person_id][side] = settlement
    return sides


def on_account_paid_on_issue_date(business_id, source_name, date_from, date_to):
    """
    How much person-payment money paid in the period the khaata settles onto
    a document of this source issued the same day the money was paid.

    The daily summary counts that on sales invoices as a cash sale: it is the
    same money as a payment naming the invoice that day, only recorded
    without the tick. It is read from the khaata as it settles now, oldest
    first, so a same-day payment counts here only once the person's older
    debts are clear - exactly when it actually reaches that day's invoice.

    Only person payments count; a credit note or an overpayment is not money
    received that day.
    """
    source = next(source for source in SOURCES if source.name == source_name)
    payment_type = PERSON_PAYMENT[source.side]
    person_ids = set(
        PartyPayment.objects
        .filter(business_id=business_id, transaction__status='C',
                transaction__type=payment_type,
                transaction__date__gte=date_from,
                transaction__date__lte=date_to)
        .values_list('person_id', flat=True)
    )
    if not person_ids:
        return 0

    total = 0.0
    for settlement in settle(business_id, source.side, person_ids).values():
        for credit, debt, applied in settlement.matches:
            if (credit.kind == 'payment' and debt.kind == 'invoice'
                    and debt.source == source.name
                    and credit.date is not None
                    and date_from <= credit.date <= date_to
                    and debt.date == credit.date):
                total += applied
    return round(total)


def attach_settlement(invoices, include_pending=False):
    """
    Set `_pool_applied` on each document - one khaata pass per person, however
    many of their documents are on the page. Drafts and cancelled documents
    get 0: they are not debts, so the pool never reaches them.

    Also sets `_settlement` so a caller can ask what settled the document
    without another pass.

    include_pending=True runs the reserving pass instead (see settle) and sets
    only `_reserved_pool_applied`, which invoice_room reads.
    """
    groups = {}
    for invoice in invoices:
        source = source_of(invoice)
        groups.setdefault((invoice.business_id, source), []).append(invoice)

    for (business_id, source), documents in groups.items():
        # The documents' people, as a subquery of the settling queries: no
        # query of its own.
        Role = source.model._meta.get_field(source.role).related_model
        role_ids = {getattr(doc, f'{source.role}_id') for doc in documents}
        person_ids = Role.objects.filter(pk__in=role_ids).values('person_id')
        if source.has_returns:
            # What the page's documents' returns pay off on them, in one
            # query, so returns_credited reads no further for any of them.
            returned, _ = sales_returns(business_id, person_ids)
            for document in documents:
                document._returns_credited = returned.get(document.id, 0.0)
        settled = settle(business_id, source.side, person_ids,
                         include_pending=include_pending)
        # Each document's side, found by its own entry. A document with no
        # entry is paid exactly by its own payments, so the pool never
        # reached it.
        side_of = {}
        for settlement in settled.values():
            for entry in settlement.debts + settlement.credits:
                if entry.source == source.name:
                    side_of[entry.id] = settlement
        for document in documents:
            settlement = side_of.get(document.id) or Settlement(source.side, None)
            applied = settlement.applied_to_invoice(document.id, source.name)
            if include_pending:
                document._reserved_pool_applied = applied
                continue
            document._settlement = settlement
            document._pool_applied = applied
    return invoices


def settlement_for_transaction(transaction):
    """
    The side of the khaata a note, person payment, refund, loan or set-off
    belongs to, or None. Its side comes from the type.
    """
    party_payment = getattr(transaction, 'party_payment', None)
    if party_payment is None or transaction.type not in TYPES:
        return None
    return settle_person(transaction.business_id, TYPES[transaction.type].side,
                         party_payment.person_id)
