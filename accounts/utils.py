from collections import defaultdict
from itertools import count
from datetime import date as date_cls, timedelta

from django.db.models import F, Q, Sum
from django.utils import timezone

from root.models import Customer, Expense, Person, Supplier
from root.utils import local_date
from inventory.models import InventoryItem
from sales.models import (
    PurchaseInvoice, PurchaseReceipt, ReturnedItem, SalesInvoice, SalesInvoiceItem,
    SalesReceipt
)
from .khaata.sources import ROLES, role_model, role_on, sources_on
from .khaata.types import OTHER_SIDE, PERSON, PERSON_PAYMENT, RECEIVABLE, SIDES, TYPES, types_where
from .models import MoneyAccount, OpeningNet, PartyOpeningBalance, PartyPayment, Transaction
from .settlement import (
    LABELS, Settlement, on_account_paid_on_issue_date, paid_back_by, settle, settle_both,
    settle_person,
)


MODULE = 'accounting'

# A receipt settles nothing until its money has cleared. Receipts with no
# transaction behind them predate the accounting module and always count.
CLEARED_RECEIPT = (
    Q(transaction_record__isnull=True) | Q(transaction_record__status='C')
)

# The two questions on-account money gets asked. CLEARED_ONLY is what a party
# owes; LIVE_ON_ACCOUNT is what a payment picker may still offer, and counts
# pending cheques because they have already claimed that money. Mirrors
# CLEARED_RECEIPT vs sales.utils.LIVE_RECEIPT on the invoice side.
CLEARED_ONLY = ('C',)
LIVE_ON_ACCOUNT = ('C', 'PEN')

def party_effect_totals(business_id, party_filter, side, statuses=CLEARED_ONLY,
                        money_only=False):
    """
    One side's khaata rows that name no document (accounts.khaata.types), as
    (settles, adds): what takes debt off the side - person payments, credit
    notes, recoveries - and what puts it back on - refunds, debit notes,
    loans. `party_filter` narrows the PartyPayment rows (by person, say).

    `statuses` answers one of two different questions, and they need different
    answers - exactly as amount_paid and invoice_room differ on the invoice
    side:

      CLEARED_ONLY   what the party actually owes. A pending cheque has paid
                     nothing yet, so it must not reduce a balance.
      ('PEN',)       what a pending cheque has already claimed, which a
                     payment picker must hold back, or the same debt can be
                     settled twice.

    Notes are always cleared, so they only ever appear in the first. Pass
    money_only to leave them out entirely.
    """
    types = Transaction.khaata_types(side, money_only=money_only)
    rows = (
        PartyPayment.objects
        .filter(business_id=business_id, transaction__status__in=statuses,
                transaction__type__in=types, **party_filter)
        .values('transaction__type')
        .annotate(total=Sum('transaction__amount'))
    )
    settles = adds = 0
    for row in rows:
        if TYPES[row['transaction__type']].effect == 'settles':
            settles += row['total'] or 0
        else:
            adds += row['total'] or 0
    return settles, adds


def receipt_date(receipt):
    """
    The day the money moved, not the day the row was typed. Backdating is
    unrestricted, so these can differ.
    """
    transaction = getattr(receipt, 'transaction_record', None)
    if transaction and transaction.date:
        return transaction.date
    return local_date(receipt.created_at)

# Invoices in these states never happened. Reporting (revenue, purchase value,
# targets) excludes only these.
CANCELLED_SALES_STATUSES = ['X']
CANCELLED_PURCHASE_STATUSES = ['C']

# Invoices that are not debts on the khaata: cancelled ones never happened and
# drafts are not confirmed yet (credit-debit-notes plan, D11). Profit and the
# sales targets use the same rule (fix plan 1.2).
NOT_A_DEBT_SALES_STATUSES = (
    SalesInvoice.CANCELLED_STATUSES + SalesInvoice.DRAFT_STATUSES)
NOT_A_DEBT_PURCHASE_STATUSES = (
    PurchaseInvoice.CANCELLED_STATUSES + PurchaseInvoice.DRAFT_STATUSES)


def has_accounting_access(request, business):
    """
    Accounting data is invisible without accounting permission (BRD rule 9).
    Admins are gated by the paid add-on flag on BusinessConfig; employees by
    their permission matrix.
    """
    user = request.user

    if not user or not user.is_authenticated or not business:
        return False

    if user.role == 'admin':
        try:
            return bool(business.config.accounting)
        except Exception as error:
            print(error)
            return False

    try:
        employee = user.emp_records.filter(business_id=business.id).first()
        if not employee:
            return False
        return bool(employee.access.permissions.get(MODULE, {}).get('view'))
    except Exception as error:
        print(error)
        return False


def parse_date(value, fallback=None):
    if not value:
        return fallback
    try:
        return date_cls.fromisoformat(str(value)[:10])
    except ValueError:
        return fallback


def month_bounds(day=None):
    day = day or timezone.localdate()
    start = day.replace(day=1)
    return start, day


def previous_month_bounds(day=None):
    day = day or timezone.localdate()
    last_day_prev = day.replace(day=1) - timedelta(days=1)
    return last_day_prev.replace(day=1), last_day_prev


# ── Party balances ────────────────────────────────────────────────────────────

def party_invoiced(business_id, customer=None, supplier=None,
                   date_from=None, date_to=None):
    """
    Everything billed to a party that is a debt: cancelled invoices never
    happened and drafts are not confirmed yet, so neither counts. The figure
    every balance starts from.

    date_from / date_to bound it on the invoice date, for the Total Business
    card's period. Balances never pass them: a balance is everything, ever.
    """
    if customer:
        invoices = (
            SalesInvoice.objects
            .filter(business_id=business_id, customer_id=customer.id)
            .exclude(status__in=NOT_A_DEBT_SALES_STATUSES)
        )
    else:
        invoices = (
            PurchaseInvoice.objects
            .filter(business_id=business_id, supplier_id=supplier.id)
            .exclude(status__in=NOT_A_DEBT_PURCHASE_STATUSES)
        )

    if date_from:
        invoices = invoices.filter(date_issued__date__gte=date_from)
    if date_to:
        invoices = invoices.filter(date_issued__date__lte=date_to)
    return invoices.aggregate(total=Sum('total'))['total'] or 0


def _party_balance(business_id, kind, party, receipts):
    """
    invoiced - paid against invoices - what settles + what adds
             + opening balance

    "What settles" is person payments and credit notes; "what adds" is
    refunds and debit notes (accounts.khaata.types), all on the role's side.
    A customer's sales returns saved after the release settle too (fix plan
    6.1), at their value.

    The role's documents are its side's only documents today, so this is the
    person's whole side (plan R4). A role whose side gains a second source
    (Services) has to add that source's documents here too.

    Three aggregates rather than a settlement pass, because list screens call
    this once per party. The engine's balance is the same figure by
    construction; accounts.tests_settlement asserts it.

    `paid` counts every cleared receipt, including one on a draft or
    cancelled invoice: that money was still received. The engine keeps it as
    credit for the same reason.
    """
    # By person: the side also carries the person's payments, loans and
    # set-offs, which name no role (register #28). The types keep it to
    # this side.
    party_filter = {'person_id': party.person_id}
    invoiced = party_invoiced(business_id, **{kind: party})
    paid = receipts.filter(CLEARED_RECEIPT).aggregate(
        total=Sum('amount'))['total'] or 0
    settles, adds = party_effect_totals(business_id, party_filter, party.SIDE)

    opening = getattr(party, 'opening_balance', None)
    opening_amount = opening.amount if opening else 0

    returned = (ReturnedItem.objects.counting()
                .filter(business_id=business_id, customer_id=party.id).value()
                if kind == 'customer' else 0)

    # What a person payment on either side pays back leaves its own side's
    # credit and the other side's advance by the same amount.
    paid_back = sum(amount for _, amount in paid_back_by(business_id, party.person_id).values())

    return round(invoiced - paid - settles + adds - returned + opening_amount + paid_back)


def customer_balance(customer, business_id):
    """
    What a customer owes (negative: what the business owes them).
    """
    receipts = SalesReceipt.objects.filter(
        sales_invoice__business_id=business_id,
        sales_invoice__customer_id=customer.id)
    return _party_balance(business_id, 'customer', customer, receipts)


def supplier_balance(supplier, business_id):
    """
    What the business owes a supplier (negative: what they owe the business),
    mirroring customer_balance.
    """
    receipts = PurchaseReceipt.objects.filter(
        purchase_invoice__business_id=business_id,
        purchase_invoice__supplier_id=supplier.id)
    return _party_balance(business_id, 'supplier', supplier, receipts)


def aging_buckets(business_id, customer):
    """
    What a customer owes, split by how long it has been owed.

    Read straight off the khaata settlement (accounts/settlement.py): the
    debts left after the pool has settled the opening balance first and then
    the oldest debts, each aged from its own date. The buckets always add up
    to the balance.
    """
    return settle_person(business_id, customer.SIDE, customer.person_id).aging()


def _khaata_sides(business_id, settled=None):
    """
    Every person's settled khaata, split by who owes whom (plan D10).

    Receivables: people whose Receivable side is in debt, and anyone whose
    Payable side runs past zero (a rebate, an advance with a supplier).
    Payables: the mirror. A row names the person, and their role on that side
    when they have one; 'party_kind' is that side's role kind, as before.
    A few queries per side, however many people. `settled` is settle_both's
    answer, when the caller has it.
    """
    receivable, payable = [], []
    settled = settled or settle_both(business_id)
    person_ids = set().union(*(found.keys() for found in settled.values()))
    # select_related: each row reads the person's role on its side.
    people = (Person.objects.filter(pk__in=person_ids)
              .select_related(*ROLES).in_bulk())
    for side, found in settled.items():
        kind = role_on(side)[0]
        for person_id, khaata in found.items():
            person = people.get(person_id)
            balance = round(khaata.balance)
            if person is None or balance == 0:
                continue
            role = _role_or_none(person, kind)
            owes_business = balance > 0 if side == RECEIVABLE else balance < 0
            row = {
                'id': role.id if role else None,
                'party_kind': kind,
                'person_id': person_id,
                'name': person.name,
                'business_name': person.business_name,
                'phone': person.phone,
                'balance': abs(balance),
                'aging': khaata.aging(),
            }
            (receivable if owes_business else payable).append(row)
    return receivable, payable


def _role_or_none(person, kind):
    """The person's role of this kind, from select_related, or None."""
    try:
        return getattr(person, kind)
    except role_model(kind).DoesNotExist:
        return None


def receivables(business_id):
    """
    Everyone who owes the business, largest first, plus aging (§6.5) - the
    customers with a balance, and any supplier holding the business's money.
    """
    rows, _ = _khaata_sides(business_id)
    totals = {'current': 0, 'days_31_60': 0, 'days_over_60': 0}
    for row in rows:
        for key in totals:
            totals[key] += row['aging'][key]

    rows.sort(key=lambda row: row['balance'], reverse=True)
    return {
        'total': sum(row['balance'] for row in rows),
        'parties': rows,
        'aging': totals,
    }


def payables(business_id):
    """
    Everyone the business owes, largest first - suppliers with a balance, and
    any customer it holds money for (an overpayment, a credit note).
    """
    _, rows = _khaata_sides(business_id)
    rows.sort(key=lambda row: row['balance'], reverse=True)
    return {'total': sum(row['balance'] for row in rows), 'parties': rows}


def opening_balance_remaining(business_id, side, person_id, opening=None,
                              include_pending=False, settlement=None,
                              pending=None):
    """
    What is still unsettled on ONE person's opening balance on one side.

    Returns (opening_balance, settled, remaining); remaining is never negative,
    and a person with no opening balance there is (0, 0, 0).

    The pool settles the opening balance before anything else (plan D5), so
    "settled" is whatever of it the side's person payments and credit notes
    have reached - read from the settlement, not summed separately.

    include_pending=True also holds back pool money sitting in a pending
    cheque, which is what a payment picker must use - otherwise a cheque for
    the whole opening balance leaves it still on offer, and clearing the
    cheque after a second payment settles the same debt twice. A pending
    cheque would settle the opening balance first when it clears, so that is
    where it is reserved. Leave it False for anything that reports what is
    owed.

    uncleared_opening_balances below calls this, and so does the settleable
    items endpoint, so the person page and the dialog can never disagree. Pass
    `opening` when the row is already in hand to save a query, and likewise
    `settlement` (the side's settle_person result) and `pending` (its pending
    pool money): a list works them out for every person at once.
    """
    if opening is None:
        opening = OpeningNet.of(
            PartyOpeningBalance.objects
            .filter(business_id=business_id, person_id=person_id)
            .on_side(side)
        )

    if opening is None:
        return 0, 0, 0

    opening_amount = opening.amount or 0
    if opening_amount <= 0:
        return opening_amount, 0, 0

    if settlement is None:
        settlement = settle_person(business_id, side, person_id)
    remaining = settlement.opening_remaining()
    settled = opening_amount - remaining
    if include_pending:
        if pending is None:
            # By person, so a pending loan repayment is held back too.
            pending, _ = party_effect_totals(
                business_id, {'person_id': person_id}, side,
                statuses=('PEN',), money_only=True,
            )
        settled += min(pending, remaining)
        remaining = max(remaining - pending, 0)

    return opening_amount, round(settled), max(round(remaining), 0)


def uncleared_opening_balances(business_id, side):
    """
    People whose pre-MarketPro opening balance on this side has not been
    settled yet, with what is left on it.

    Deliberately NOT the same figure as payables()/receivables(). Those are the
    whole relationship - documents included. This is only the balance carried
    across from the paper khaata at onboarding. The side's pool (person
    payments, credit notes, a credit opening balance, overpayments) settles it
    before anything else, so:

        remaining = opening balance - what the pool has reached of it

    Each row names the person, and their role on this side when they have one.
    """
    rows = []
    total = 0

    # Each person's openings on this side, netted; only what comes out owed
    # is an opening balance to clear.
    by_person = defaultdict(list)
    for row in (PartyOpeningBalance.objects
                .filter(business_id=business_id).on_side(side)):
        by_person[row.person_id].append(row)
    nets = {person_id: OpeningNet.of(found) for person_id, found in by_person.items()}
    nets = {person_id: net for person_id, net in nets.items() if net.amount > 0}
    kind = role_on(side)[0]
    people = (Person.objects.filter(pk__in=list(nets))
              .select_related(*ROLES).order_by('id'))
    person_ids = list(nets)
    settlements = settle(business_id, side, person_ids)
    # By person, so a pending loan repayment is held back with the rest of
    # the person's pending money on this side.
    pending_payment = {
        row['person_id']: row['total'] or 0
        for row in PartyPayment.objects
        .filter(business_id=business_id, transaction__status='PEN',
                transaction__type__in=Transaction.khaata_types(
                    side, 'settles', money_only=True),
                person_id__in=person_ids)
        .values('person_id')
        .annotate(total=Sum('transaction__amount'))
    }

    for person in people:
        opening = nets[person.id]
        settlement = settlements.get(person.id) or Settlement(side, person.id)

        # This is a payment PICKER, so `balance` is what can still be
        # allocated, not what is still owed. A pending cheque has claimed its
        # share already; offering it again would settle the same debt twice.
        opening_amount, settled, owed = opening_balance_remaining(
            business_id, side, person.id, opening=opening, settlement=settlement)
        _, claimed, remaining = opening_balance_remaining(
            business_id, side, person.id, opening=opening, include_pending=True,
            settlement=settlement, pending=pending_payment.get(person.id, 0))

        if remaining <= 0:
            continue

        role = _role_or_none(person, kind)
        total += remaining
        rows.append({
            'id': role.id if role else None,
            'person_id': person.id,
            'name': person.name,
            'business_name': person.business_name,
            'phone': person.phone,
            'opening_balance': opening_amount,
            'settled': settled,
            'owed': owed,
            'reserved': max(claimed - settled, 0),
            'balance': remaining,
        })

    rows.sort(key=lambda row: row['balance'], reverse=True)
    return {'total': total, 'parties': rows}


# ── Khaata ────────────────────────────────────────────────────────────────────

# Same-day order on the khaata (fix plan 4, rule 1): what the person stood at,
# then what they took on, then what they paid, then notes and refunds. Typing
# order only breaks a tie inside one of these.
WALK_ORDER = {
    'opening': 0,
    'invoice': 1, 'loan_given': 1, 'loan_received': 1,
    'payment': 2, 'loan_recovered': 2, 'loan_repayment': 2, 'set_off': 2,
    'credit_note': 3, 'debit_note': 3, 'refund': 3, 'sales_return': 3,
}


def _walk_key(row):
    """The order the khaata walks its rows in, oldest first."""
    return (row['date'], row.get('_order', 2), row['_seq'])


def _side_rows(business_id, side, person, paid_back=None):
    """
    One side of a person's khaata, unsorted: their opening balances that net
    on it, every document of every source on the side with its own payments
    and returns, and every money row of this side naming the person - person
    payments, notes, refunds, loans and set-offs. Naam is what puts the side
    up; jama what brings it down.

    A person payment that pays back the other side's advance
    (settlement._pay_back) is here for what it leaves on its own side, and on
    the other side for what it pays back, marked _back and _back_from.
    `paid_back` is settlement.paid_back_by, when the caller has it.

    Each row carries `role`: the role its document or type belongs to, or
    'person' for openings, person payments, loans and set-offs. Hidden on
    the screens for now (plan, Screens).
    """
    rows = []
    # The person's opening balances that net on this side: one row each,
    # an advance (a Payable opening of a customer, say) as jama.
    openings = PartyOpeningBalance.objects.filter(
        business_id=business_id, person_id=person.id).on_side(side)
    for opening in openings:
        signed = opening.signed_amount
        rows.append({
            'date': opening.as_of_date.isoformat(),
            '_seq': '',
            '_order': WALK_ORDER['opening'],
            'role': PERSON,
            'description': 'Opening balance',
            'reference': None,
            'naam': signed if signed > 0 else 0,
            'jama': -signed if signed < 0 else 0,
        })

    for source in sources_on(side):
        rows.extend(_source_rows(business_id, source, person))

    # Everything that names no document, by person, so payments, loans and
    # set-offs are here whatever roles the person has. A payment, credit
    # note, recovery or set-off lowers this side; a refund, debit note or
    # loan raises it.
    descriptions = {
        t: (LABELS[TYPES[t].kind],
            'jama' if TYPES[t].effect == 'settles' else 'naam',
            WALK_ORDER.get(TYPES[t].kind, 2))
        for t in types_where(side=side)
    }
    if paid_back is None:
        paid_back = paid_back_by(business_id, person.id)
    on_account = PartyPayment.objects.filter(
        business_id=business_id, transaction__status='C',
        transaction__type__in=list(descriptions), person_id=person.id,
    ).select_related('transaction')
    for payment in on_account:
        txn = payment.transaction
        description, column, order = descriptions[txn.type]
        _, back = paid_back.get(txn.id, (side, 0))
        rows.append({
            **({'_back': txn.id} if back else {}),
            'date': txn.date.isoformat(),
            '_seq': payment.created_at.isoformat(),
            '_order': order,
            'role': TYPES[txn.type].owner,
            'description': description,
            'reference': txn.set_off_reference or txn.reference,
            'naam': txn.amount if column == 'naam' else 0,
            'jama': txn.amount - back if column == 'jama' else 0,
        })

    from_other = {txn_id: back for txn_id, (own, back) in paid_back.items() if own != side}
    for payment in PartyPayment.objects.filter(
            transaction_id__in=list(from_other)).select_related('transaction'):
        txn = payment.transaction
        rows.append({
            '_back_from': txn.id,
            'date': txn.date.isoformat(),
            '_seq': payment.created_at.isoformat(),
            '_order': WALK_ORDER['payment'],
            'role': TYPES[txn.type].owner,
            'description': LABELS['payment'],
            'reference': txn.reference,
            'naam': from_other[txn.id],
            'jama': 0,
        })

    return [row for row in rows if row['date']]


def _source_rows(business_id, source, person):
    """
    One source's documents of this person, each document's own cleared
    payments, and (for sales invoices) its returns, as khaata rows.
    """
    rows = []
    Document = source.model
    documents = (
        Document.objects
        .filter(business_id=business_id, **{source.person_path: person.id})
        .exclude(status__in=Document.CANCELLED_STATUSES + Document.DRAFT_STATUSES)
    )
    for document in documents:
        rows.append({
            # date_issued, not created_at: a backdated document has to sit on
            # the day it happened, or the khaata and the targets disagree
            # about which period it belongs to.
            'date': local_date(document.date_issued).isoformat()
            if document.date_issued else None,
            '_seq': document.created_at.isoformat(),
            '_order': WALK_ORDER['invoice'],
            '_invoice': f'{source.prefix}{document.id}',
            'role': source.role,
            'description': source.label,
            'reference': document.invoice_number or str(document.id),
            'naam': document.total or 0,
            'jama': 0,
        })

    link = source.receipt_link
    receipts = source.receipt_model.objects.filter(
        **{f'{link}__business_id': business_id,
           f'{link}__{source.person_path}': person.id},
    ).filter(CLEARED_RECEIPT).select_related(link, 'transaction_record')
    for receipt in receipts:
        document = getattr(receipt, link)
        rows.append({
            'date': receipt_date(receipt).isoformat(),
            '_seq': receipt.created_at.isoformat(),
            '_order': WALK_ORDER['payment'],
            # The document this payment names (fix plan 4, rule 2).
            '_for': f'{source.prefix}{document.id}',
            'role': source.role,
            'description': source.receipt_label,
            'reference': document.invoice_number or str(document.id),
            'naam': 0,
            'jama': receipt.amount or 0,
        })

    if source.has_returns:
        # Sales returns, on their own date (fix plan 6.1): a Credit. One from
        # an invoice names it, so the walk takes it as that invoice's own,
        # like its payments.
        returns = (ReturnedItem.objects.counting().with_value()
                   .filter(business_id=business_id, customer__person_id=person.id)
                   .select_related('invoice_item__sales_invoice'))
        for returned in returns:
            invoice = returned.invoice_item.sales_invoice if returned.invoice_item else None
            row = {
                'date': local_date(returned.return_date).isoformat(),
                '_seq': returned.created_at.isoformat(),
                '_order': WALK_ORDER['sales_return'],
                'role': source.role,
                'description': LABELS['sales_return'],
                'reference': ((invoice.invoice_number or str(invoice.id)) if invoice
                              else f'Return #{returned.id}'),
                'naam': 0,
                'jama': returned.amount or 0,
            }
            if invoice is not None:
                row['_for'] = f'{source.prefix}{invoice.id}'
            rows.append(row)
    return rows


# Debit and Credit, the way the books put them (fix plan 3.1). Naam is what
# raises a side and jama what lowers it. On Receivable (they owe you) a raise
# is a Debit; on Payable (you owe them) a raise is a Credit.
def _debit_credit(row, side):
    if side == 'payable':
        return row['jama'], row['naam']
    return row['naam'], row['jama']


# The both-sides view's side for a row that moves both sides at once: an
# advance applied (owner, 13 Dec 2026). Its `parts` say how far it moves each.
BOTH = 'both'


def _both_debit_credit(parts):
    """Debit and Credit of a row on both sides: each side's part as that side
    books it, so lowering Receivable is a Credit and lowering Payable a Debit."""
    debit = credit = 0
    for side, part in parts.items():
        d, c = _debit_credit({'naam': max(part, 0), 'jama': max(-part, 0)}, side)
        debit += d
        credit += c
    return debit, credit


def _moves(row, key):
    """How far a row moves side `key` (None: a one-side ledger's only side)."""
    if row.get('side') == BOTH:
        return row['parts'].get(key, 0)
    return row['naam'] - row['jama'] if row.get('side') == key else 0


# Working keys of the walk, never sent.
WALK_KEYS = ('_seq', '_order', '_invoice', '_for', '_back', '_back_from')


def _finish_ledger(rows, date_from, date_to, sides=None, side=None):
    """
    Sort, carry everything before date_from in as one figure, and add the
    running balance. With `sides` (the both-sides view) each side keeps its
    own running balance and brought-forward figure - never one netted
    balance (register #25). `side` names the one side otherwise. Every row
    gets its Debit and Credit for its side.
    """
    rows.sort(key=_walk_key)
    for row in rows:
        for key in WALK_KEYS:
            row.pop(key, None)
        if row.get('side') == BOTH:
            row['debit'], row['credit'] = _both_debit_credit(row['parts'])
        else:
            row['debit'], row['credit'] = _debit_credit(row, row.get('side') or side)

    keys = sides or [None]
    brought_forward = {key: 0 for key in keys}
    if date_from:
        cutoff = date_from.isoformat()
        for row in rows:
            if row['date'] < cutoff:
                for key in keys:
                    brought_forward[key] += _moves(row, key)
        rows = [row for row in rows if row['date'] >= cutoff]
    if date_to:
        rows = [row for row in rows if row['date'] <= date_to.isoformat()]

    running = dict(brought_forward)
    for row in rows:
        for key in keys:
            running[key] += _moves(row, key)
        if sides:
            for key in sides:
                row[f'{key}_balance'] = running[key]
        else:
            row['balance'] = running[None]

    if sides:
        return {
            'rows': rows,
            'brought_forward': {key: round(value) for key, value in brought_forward.items()},
            'closing_balance': {key: round(value) for key, value in running.items()},
        }
    return {
        'side': side,
        'rows': rows,
        'brought_forward': round(brought_forward[None]),
        'closing_balance': running[None],
    }


def party_ledger(business_id, customer=None, supplier=None,
                 date_from=None, date_to=None):
    """
    One role's khaata: every invoice raised and every payment made, in date
    order, with a running balance - plus the person's loans and set-offs on
    that side. Naam is what they owe; jama is what they have paid.
    """
    role = customer or supplier
    rows = _rounded_running(_side_rows(business_id, role.SIDE, role.person))
    return _finish_ledger(rows, date_from, date_to, side=role.SIDE)


def _rounded_running(rows):
    """
    Whole-rupee rows that add up to the rounded balance. Invoice totals and
    receipts carry fractions (FloatField); rounding each row on its own and
    adding those up drifts from the cards, which add the exact amounts and
    round once (2026-11-23 production check: 1 and 2 PKR). So each row shows
    how far it moves the rounded running balance instead: one row may read a
    rupee off its own rounded amount, but the khaata always closes on the
    card's figure.
    """
    rows.sort(key=_walk_key)
    balance = 0
    for row in rows:
        before = round(balance)
        balance += row['naam'] - row['jama']
        change = round(balance) - before
        row['naam'] = change if change > 0 else 0
        row['jama'] = -change if change < 0 else 0
    return rows


def person_ledger(business_id, person, side='both', date_from=None, date_to=None):
    """
    A person's khaata (register #25), by the person's two sides: side=
    'receivable' or 'payable' gives one side with one running balance;
    'both' gives every row tagged with its side and a running balance per
    side.

    Each side's rows run on that side, and whatever takes it below zero is
    on the other side: a
    customer who pays 15,000 against 10,000 owed clears the 10,000 on
    Receivable and leaves 5,000 on Payable (the advance), and the next sale
    uses the advance up there first. So neither side's running balance goes
    negative, and each closes on what the cards show (root.people
    .side_balances). With 'both' the payment is one row of 15,000 that moves
    both balances; a one-side view shows only that side's part.
    """
    rows = _person_side_rows(business_id, person)
    if side in SIDES:
        rows = _join_parts([row for row in rows if row['side'] == side])
        for row in rows:
            row.pop('side')
            row.pop('_pair', None)
        return _finish_ledger(rows, date_from, date_to, side=side)
    return _finish_ledger(_merge_pairs(rows), date_from, date_to, sides=list(SIDES))


def _merge_pairs(rows):
    """
    The both-sides view shows an advance applied as one row (owner, 13 Dec
    2026): it lowers Receivable and Payable together, a Credit on Receivable
    and a Debit on Payable, where it used to be two rows, one per side. Each
    one-side view keeps its own side's row.
    """
    out, merged = [], {}
    for row in _join_parts(rows):
        pair = row.pop('_pair', None)
        if pair is None:
            out.append(row)
            continue
        part = row['naam'] - row['jama']
        if pair in merged:
            parts = merged[pair]['parts']
            parts[row['side']] = parts.get(row['side'], 0) + part
            continue
        merged[pair] = {**row, 'side': BOTH, 'parts': {row['side']: part}}
        out.append(merged[pair])
    return out


def _join_parts(rows):
    """
    One entry, one row (K16, owner 19 Dec 2026). An entry that moves both
    sides comes from the walk in parts - a payment past what is owed, or one
    that pays back the other side's advance - and reads as one row of its
    whole amount: 50,000 paid against 20,000 owed is Debit 50,000, leaving
    Payable 0 and Receivable 30,000. Its naam and jama are the whole entry's,
    on its own side. An entry whose parts all land on one side is a plain row
    there, which is also how a one-side view joins them.
    """
    out, joined = [], {}
    for row in rows:
        split = row.pop('_split', None)
        if split is None:
            out.append(row)
            continue
        key, own, text = split
        part = row['naam'] - row['jama']
        if key not in joined:
            joined[key] = (row, own, text, {})
            out.append(row)
        parts = joined[key][3]
        parts.setdefault(row['side'], []).append(part)
    for row, own, text, parts in joined.values():
        if sum(map(len, parts.values())) == 1:
            continue
        sums = {side: sum(found) for side, found in parts.items() if sum(found)}
        if len(sums) == 2:
            whole = sums[own] - sums[OTHER_SIDE[own]]
            row.update(side=BOTH, parts=sums)
        else:
            row['side'], whole = next(iter(sums.items()), (own, 0))
        row.update(description=text, naam=max(whole, 0), jama=max(-whole, 0))
    return out


def _person_side_rows(business_id, person):
    """
    Every khaata row of the person, put on the side it moves. Walks each
    side in date order with its signed running balance: the part of a row
    that moves the balance on its own side stays there, and the
    part past zero goes to the other side, marked as the advance it makes or
    uses. A row that does both appears twice here, once per side, with the same
    date and reference; the both-sides view shows it as one (_merge_pairs).

    An invoice takes all its own payments first (owner's rule, 27 Nov 2026),
    as the settlement does: the part its payments will cover waits on its
    own side for them and never touches an advance. Only what they
    leave unpaid is open to the advance. So a customer with an advance who
    pays an invoice separately keeps the advance, with no advance rows.

    Amounts are whole rupees: each part is how far the row moves the ROUNDED
    running balance (see _rounded_running), so each side closes on exactly
    the card's figure, which rounds each side's balance once.
    """
    type_labels = dict(Transaction.TYPE_CHOICES)
    out = []
    # Ties the two halves of each advance applied (one per side), which the
    # both-sides view shows as one row (_merge_pairs).
    pairs = count(1)
    # And the parts of an entry that moves both sides (_join_parts): the key
    # they share, the entry's own side and its plain description.
    splits = count(1)
    paid_back = paid_back_by(business_id, person.id)
    for own in SIDES:
        other = OTHER_SIDE[own]
        payment_label = type_labels[PERSON_PAYMENT[own]]
        rows = _side_rows(business_id, own, person, paid_back)
        rows.sort(key=_walk_key)
        invoice_dates = {row['_invoice']: row['date']
                         for row in rows if row.get('_invoice')}

        def early(row):
            """A payment on an invoice, dated before the invoice."""
            target = row.get('_for')
            return bool(target and row['jama'] and not row['naam']
                        and invoice_dates.get(target, '') > row['date'])

        # What each invoice's own payments come to (on or after its date):
        # the part of the invoice that waits for them.
        own_paid = defaultdict(float)
        for row in rows:
            if row.get('_for') in invoice_dates and not early(row):
                own_paid[row['_for']] += row['jama'] - row['naam']

        # Payments made on an invoice before its date (fix plan 4, rule 2;
        # old records only, as such payments are refused now) are kept for
        # that invoice: an advance on the other side that no other invoice
        # can use. Exact amounts; each row shows how far it moves the rounded
        # total, like the balance below.
        held = {}
        held_as = {}
        # balance: the side less what invoices hold for their own payments
        # (waiting); waiting sits on this side.
        balance = 0
        waiting = 0
        waits_for = {}

        # The advances on the other side, oldest first: [where it came from,
        # whole rupees left]. Used up oldest first, like the settlement, so
        # each "advance applied" row can name the payment it came from.
        advances = []

        def source_of(row, label):
            """'Payment Received of 01/03/2026 (RCPT-9)', say."""
            base = label.split(' · ')[0]
            if base == LABELS['payment']:
                base = payment_label
            day = row['date']
            text = f'{base} of {day[8:10]}/{day[5:7]}/{day[:4]}'
            return f"{text} ({row['reference']})" if row.get('reference') else text

        def use_advances(amount):
            """Take `amount` from the oldest advances: [(source, amount)]."""
            taken = []
            while amount > 0 and advances:
                source, left = advances[0]
                part = min(left, amount)
                taken.append((source, part))
                amount -= part
                if part == left:
                    advances.pop(0)
                else:
                    advances[0][1] = left - part
            if amount > 0:
                taken.append((None, amount))
            return taken

        def sides():
            return max(balance, 0) + waiting, max(-balance, 0)

        def walk(row, change, description, past_zero=None, wait=0):
            """Move the side's balance; put each part on the side it moves."""
            nonlocal balance, waiting
            own_before, other_before = sides()
            balance += change
            waiting += wait
            own_after, other_after = sides()
            own_part = round(own_after) - round(own_before)
            other_part = round(other_after) - round(other_before)
            if other_part < 0 <= own_part:
                # A row that uses up an advance (owner, 28 Nov 2026): it shows
                # at its full amount on its own side, then the advance is
                # applied - lowering this side and the other - each naming the
                # payment the advance came from. Same balances as showing only
                # the part the advance didn't cover. One row per side here;
                # the both-sides view shows the two as one (13 Dec 2026).
                out.append(_part_row(row, own, own_part - other_part, description))
                # The invoice is in the reference, so the rows name only the
                # advance: "Advance applied · Payment Received of 01/03/2026".
                for source, used in use_advances(-other_part):
                    origin = f' · {source}' if source else ''
                    pair = next(pairs)
                    out.append({**_part_row(
                        row, own, -used, f'Advance applied{origin}'), '_pair': pair})
                    out.append({**_part_row(
                        row, other, -used, f'Advance applied{origin}'), '_pair': pair})
                return True
            split = None
            if '_back' in row:
                split = (('back', row['_back']), own, description)
            elif own_part and other_part and past_zero is None:
                split = (next(splits), own, description)
            for part_side, part in ((own, own_part), (other, other_part)):
                if not part:
                    continue
                text = description
                if part_side == other:
                    text = past_zero or (description + (
                        ' · advance' if part > 0 else ' · against advance'))
                    if part > 0:
                        advances.append([source_of(row, past_zero or description), part])
                    else:
                        use_advances(-part)
                placed = _part_row(row, part_side, part, text)
                if split is not None:
                    placed['_split'] = split
                out.append(placed)
            return own_part or other_part

        for row in rows:
            if '_back_from' in row:
                # A payment on the other side that brings this side's advance
                # back: a part of that payment's row, not a row of its own.
                own_before, other_before = sides()
                balance += row['naam']
                own_after, other_after = sides()
                returned = round(other_before) - round(other_after)
                if returned > 0:
                    use_advances(returned)
                for part_side, part in ((own, round(own_after) - round(own_before)),
                                        (other, -returned)):
                    if part:
                        out.append({**_part_row(row, part_side, part, row['description']),
                                    '_split': (('back', row['_back_from']), other,
                                               row['description'])})
                continue
            target = row.get('_for')
            if early(row):
                before = round(sum(held.values()))
                held[target] = held.get(target, 0) + row['jama']
                held_as.setdefault(target, []).append(
                    (row['description'], source_of(row, row['description'])))
                part = round(sum(held.values())) - before
                out.append(_part_row(
                    row, other, part,
                    row['description'] + ' · advance for its invoice'))
                continue

            change = row['naam'] - row['jama']
            wait = 0
            invoice = row.get('_invoice')
            if invoice and row['naam'] > 0:
                # The part its own payments will pay waits for them.
                wait = min(row['naam'], max(own_paid.get(invoice, 0), 0))
                waits_for[invoice] = wait
            elif target in waits_for and row['jama'] > 0:
                # Its own payment clears what was waiting for it.
                wait = -min(row['jama'], waits_for[target])
                waits_for[target] += wait
            if not walk(row, change - wait, row['description'], wait=wait) and '_back' not in row:
                out.append({**row, 'side': own, 'naam': 0, 'jama': 0})

            # The invoice its advance was kept for: the invoice stands at its
            # full amount, then the advance is applied against it, all of it.
            # Any of it past the invoice carries on like other money.
            if invoice in held:
                paid = held_as.pop(invoice)
                origin = ', '.join(source for _, source in paid)
                before = round(sum(held.values()))
                used = held.pop(invoice)
                released = round(sum(held.values())) - before
                start = len(out)
                walk(row, -used, f'Advance applied · {origin}',
                     past_zero=paid[0][0] + ' · advance')
                if released:
                    pair = next(pairs)
                    for applied in out[start:]:
                        if (applied['side'] == own and '_pair' not in applied
                                and applied['description'] == f'Advance applied · {origin}'):
                            applied['_pair'] = pair
                            break
                    out.append({**_part_row(
                        row, other, released, f'Advance applied · {origin}'), '_pair': pair})
        # Every kept invoice is in `rows` and comes after its advance, and
        # every invoice's own payments clear what waits for them, so `held`
        # and `waiting` are empty here and each side closes on the card's
        # figure.
    return out


def _part_row(row, side, part, description):
    """One side's part of a khaata row: a positive part raises that side."""
    return {
        **row,
        'side': side,
        'description': description,
        'naam': part if part > 0 else 0,
        'jama': -part if part < 0 else 0,
    }


# ── Roznamcha ─────────────────────────────────────────────────────────────────

def day_book(business_id, day, date_to=None):
    """
    The roznamcha: one day, grouped by account, with opening and closing
    balances and totals (§6.7).

    With date_to it covers day..date_to - the Book of Business - opening on
    the balance the night before `day` and closing on the one at date_to.
    """
    date_to = date_to or day
    previous_day = day - timedelta(days=1)
    transactions = Transaction.objects.day_book(business_id, day, date_to)

    accounts = (MoneyAccount.objects.for_business(business_id).active()
                .with_balance(previous_day))
    sections = []
    # The shop's money in and out. A transfer between two of its own accounts
    # is neither: it shows on both accounts' tables and moves both balances,
    # but stays out of these totals (fix plan 1.1).
    total_in = 0
    total_out = 0
    transfers = 0
    # Cash counts, by direction, so the summary can name them (fix plan 1.1).
    adjustments_in = 0
    adjustments_out = 0

    for account in accounts:
        rows = []
        account_in = 0
        account_out = 0
        opening = account.balance_value
        # Worked out oldest-first, in the order the money moved; only cleared
        # money moves it, so a pending cheque leaves the balance as it was
        # (fix plan 3.2). The screen shows the rows newest-first.
        balance = opening

        for txn in transactions:
            involved = (
                txn.account_id == account.id
                or txn.transfer_account_id == account.id
            )
            if not involved:
                continue

            is_transfer = txn.type == 'transfer'
            if txn.transfer_account_id == account.id:
                # Money arriving from another of the shop's own accounts.
                inflow, outflow = txn.amount, 0
            elif txn.direction == 'in':
                inflow, outflow = txn.amount, 0
            elif txn.direction == 'out' or is_transfer:
                inflow, outflow = 0, txn.amount
            else:
                inflow = txn.amount if txn.amount > 0 else 0
                outflow = -txn.amount if txn.amount < 0 else 0

            if txn.status == 'C':
                account_in += inflow
                account_out += outflow
                balance += inflow - outflow
                if is_transfer:
                    # Counted once, on the account it left.
                    transfers += outflow
                else:
                    total_in += inflow
                    total_out += outflow
                    if txn.type == 'cash_adjustment':
                        adjustments_in += inflow
                        adjustments_out += outflow

            rows.append({
                'id': txn.id,
                'date': txn.date.isoformat() if txn.date else None,
                'type': txn.type,
                'amount': txn.amount,
                'payment_method': txn.payment_method,
                'status': txn.status,
                'reference': txn.reference,
                'notes': txn.notes,
                'money_in': inflow,
                'money_out': outflow,
                'balance': balance,
            })

        sections.append({
            'account_id': account.id,
            'account_name': account.name,
            'account_type': account.type,
            'opening_balance': opening,
            'rows': rows,
            'money_in': account_in,
            'money_out': account_out,
            'closing_balance': opening + account_in - account_out,
        })

    return {
        'date': day.isoformat(),
        'date_from': day.isoformat(),
        'date_to': date_to.isoformat(),
        'accounts': sections,
        'total_money_in': total_in,
        'total_money_out': total_out,
        'total_transfers': transfers,
        'cash_adjustments_in': adjustments_in,
        'cash_adjustments_out': adjustments_out,
    }


def _with_other(total, lines):
    """
    The named lines, an `other` line for whatever they leave out (refunds,
    other payments), and the total - so the lines always add up to the total
    (register #8). Transfers between the shop's own accounts are in neither
    the lines nor the total (fix plan 1.1).
    """
    other = round(total - sum(lines.values()))
    return {**lines, 'other': other, 'total': total}


def daily_summary(business_id, day, date_to=None):
    """
    The end-of-day picture (§6.9) — what came in, what went out, what is left,
    and what is owed.

    With date_to it summarises day..date_to (the Book of Business). Receivable
    and payable stay as they stand today: they are balances, not flows.
    """
    date_to = date_to or day
    book = day_book(business_id, day, date_to)
    # The receivable and payable totals of receivables() and payables(), from
    # one settlement of every khaata rather than one each.
    settled = settle_both(business_id)
    receivable_rows, payable_rows = _khaata_sides(business_id, settled)
    totals = Transaction.objects.totals_by_type(business_id, day, date_to)
    salary_expenses = Transaction.objects.salary_expense_total(
        business_id, day, date_to)

    credit_extended = (
        SalesInvoice.objects
        .filter(business_id=business_id,
                date_issued__date__gte=day, date_issued__date__lte=date_to)
        # A draft extends no credit yet (plan D11).
        .exclude(status__in=NOT_A_DEBT_SALES_STATUSES)
        .aggregate(total=Sum('total'))['total'] or 0
    )
    # Cash sales are money that pays an invoice on its issue date: a payment
    # naming it that day, or on-account money the khaata settles onto it from
    # the same day. Whatever an invoice is not paid that day is credit
    # extended, and anything paid on it later is udhaar recovered - otherwise
    # it read as a sale and, subtracted from credit_extended, hid the credit
    # actually given.
    named_later = Transaction.objects.sale_payments_after_issue(
        business_id, day, date_to)
    on_account_same_day = on_account_paid_on_issue_date(
        business_id, 'sales_invoice', day, date_to)
    cash_sales = (totals.get('sale_payment', 0) - named_later
                  + on_account_same_day)
    udhaar_recovered = (totals.get('payment_received', 0) - on_account_same_day
                        + named_later)

    cheques_due = [
        {
            'id': txn.id,
            'cheque_number': txn.cheque_number,
            'amount': txn.amount,
            'due_date': txn.cheque_due_date.isoformat()
            if txn.cheque_due_date else None,
            'type': txn.type,
        }
        for txn in Transaction.objects.pending_cheques(business_id)
        .filter(cheque_due_date__lte=date_to)
    ]

    return {
        'date': day.isoformat(),
        'date_from': day.isoformat(),
        'date_to': date_to.isoformat(),
        'accounts': [
            {
                'account_name': section['account_name'],
                'opening_balance': section['opening_balance'],
                'closing_balance': section['closing_balance'],
            }
            for section in book['accounts']
        ],
        'money_in': _with_other(book['total_money_in'], {
            'cash_sales': cash_sales,
            'udhaar_recovered': udhaar_recovered,
            # Loans have their own line (register #8): money borrowed, and
            # money lent out coming back. Neither is income.
            'loans': (totals.get('loan_received', 0)
                      + totals.get('loan_recovered', 0)),
            'other_income': (
                totals.get('other_income', 0)
                + totals.get('owner_capital', 0)
                + totals.get('purchase_return_refund', 0)
            ),
            # A cash count that found more than the books said.
            'cash_adjustments': book['cash_adjustments_in'],
        }),
        'money_out': _with_other(book['total_money_out'], {
            # Salaries are expenses in the salary category now, not their own
            # type, so their share moves out of the expenses line and into the
            # salaries one. Without this the expenses line would quietly
            # absorb them and salaries would read 0 (BRD 6.9 wants both).
            # Legacy salary_payment rows keep counting, so history is unchanged.
            'expenses': totals.get('expense', 0) - salary_expenses,
            'supplier_payments': (
                totals.get('payment_made', 0)
                + totals.get('purchase_payment', 0)
            ),
            'salaries': totals.get('salary_payment', 0) + salary_expenses,
            # Money paid on service invoices, to workers (Services plan, P11).
            # A Payment Made to a worker is on account, with the others above.
            'service_payments': totals.get('service_purchase_payment', 0),
            'drawings': totals.get('owner_drawings', 0),
            # Loans repaid, and money lent out.
            'loans': (totals.get('loan_repayment', 0)
                      + totals.get('loan_given', 0)),
            # A cash count that found less.
            'cash_adjustments': book['cash_adjustments_out'],
        }),
        # Moved between the shop's own accounts in the period: not money in or
        # out, so not in either total.
        'transfers': book['total_transfers'],
        'credit_extended': round(max(credit_extended - cash_sales, 0)),
        # Loans made in the period, and what was paid off any loan in it: the
        # recoveries and repayments naming one, and what the khaata settled
        # them with (owner, 19 Dec 2026).
        'loans': {
            side_name: {
                'amount': totals.get(loan_type, 0),
                'paid_back': round(sum(khaata.loans_paid(day, date_to)
                                       for khaata in settled[TYPES[loan_type].side].values())),
            }
            for side_name, loan_type in (('given', 'loan_given'), ('received', 'loan_received'))
        },
        'total_receivable': sum(row['balance'] for row in receivable_rows),
        'total_payable': sum(row['balance'] for row in payable_rows),
        'pending_cheques': cheques_due,
        'profit': profit_estimate(business_id, day, date_to),
    }


# ── Munafa ────────────────────────────────────────────────────────────────────

def profit_estimate(business_id, date_from, date_to):
    """
    Revenue less cost of goods sold less expenses. An estimate only — it is
    exactly as accurate as the data entered (§6.11). Revenue leaves out the
    sales tax the invoices collect, reported beside it as sales_tax.

    Extra charges are in revenue, because `total` carries them, and each one
    is also recorded as an "invoice_extra_charge" expense (sync_charge_expenses
    in sales/utils.py), which the expense total below picks up. The two cancel,
    so a charge nets to nothing in profit.
    """
    sales = (
        SalesInvoice.objects
        .filter(business_id=business_id,
                date_issued__date__gte=date_from,
                date_issued__date__lte=date_to)
        # A draft isn't a sale yet: the same rule as the khaata (fix plan 1.2).
        .exclude(status__in=NOT_A_DEBT_SALES_STATUSES)
        .aggregate(total=Sum('total'), tax=Sum('tax_total'))
    )
    # Sales tax is collected for the government, not earned (fix plan 5.1):
    # revenue is the invoices less their tax. Extra charges stay in: their
    # expense takes them back out, and a charge the shopkeeper keeps is
    # revenue.
    sales_tax = sales['tax'] or 0
    revenue = (sales['total'] or 0) - sales_tax

    # Each sale at the cost saved on its line when it was sold (fix plan
    # 5.4): the product's average cost on the sale's date. A later purchase
    # no longer reprices a past month. A line with no saved cost - nothing
    # has priced it, or the go-live command has not run yet - takes the
    # stock row's cost today, as profit always did.
    current_cost = dict(
        InventoryItem.objects.filter(business_id=business_id)
        .values_list('product_id', 'unit_cost'))
    items = (
        SalesInvoiceItem.objects
        .filter(sales_invoice__business_id=business_id,
                sales_invoice__date_issued__date__gte=date_from,
                sales_invoice__date_issued__date__lte=date_to)
        .exclude(sales_invoice__status__in=NOT_A_DEBT_SALES_STATUSES)
        .only('product_id', 'quantity', 'returned_quantity', 'unit_cost_at_sale')
    )
    cogs = sum(
        item.net_quantity * (item.unit_cost_at_sale if item.unit_cost_at_sale is not None
                             else current_cost.get(item.product_id) or 0)
        for item in items)

    # Sales returns, in the month they came back (fix plan 6.1). Their value,
    # without tax, comes off revenue; sales tax collected stays as invoiced
    # (owner, 4 Dec). Their cost comes off cost of goods sold only once they
    # are restocked, at what the cost walk put them back into stock at; one
    # never restocked - damaged, thrown away - keeps its cost as a loss.
    # Returns saved before the release are already out of their invoices'
    # totals and net quantities above, so they are not here.
    returns = ReturnedItem.objects.counting().filter(
        business_id=business_id,
        return_date__date__gte=date_from, return_date__date__lte=date_to)
    sales_returns = returns.value()
    revenue -= sales_returns
    cogs -= sum(
        returned.quantity * returned.unit_cost
        for returned in returns.filter(return_type='to_inventory', unit_cost__isnull=False)
        .only('quantity', 'unit_cost'))

    # The transaction linked to an expense owns that expense's date, because
    # Expense itself has no date field and backdating is unrestricted. Dating
    # these by created_at - the row's insertion timestamp - put a backdated
    # expense in a different month here than in day_book and daily_summary,
    # which read Transaction. It also contradicted the salary line below, which
    # has always dated through Transaction.
    #
    # An expense with no transaction behind it predates the accounting module;
    # it keeps its created_at so it is not silently dropped by the join.
    expenses = (
        Expense.objects
        .filter(business_id=business_id)
        .with_expense_date()
        .in_range('expense_date', date_from, date_to)
        .aggregate(total=Sum('amount'))['total'] or 0
    )

    by_type = Transaction.objects.totals_by_type(business_id, date_from, date_to)
    salaries = by_type.get('salary_payment', 0)

    # Notes, dated by their own date (credit-debit-notes plan, 5.5). A credit
    # note to a customer gives back revenue and a debit note adds to it. A
    # supplier's credit note (a target rebate) is money the business keeps, so
    # it adds to profit on its own line rather than through COGS, which is
    # read from each sale's saved cost; a supplier's debit note takes it away.
    revenue += (by_type.get('customer_debit_note', 0)
                - by_type.get('customer_credit_note', 0))
    supplier_credits = (by_type.get('supplier_credit_note', 0)
                        - by_type.get('supplier_debit_note', 0))

    # Service invoice lines that add to no stock, on the invoice date
    # (Services plan, P1, P11). A line that adds to stock reaches profit
    # through the cost of what is sold.
    from services.reports import service_expenses as _service_expenses
    service_expenses = _service_expenses(business_id, date_from, date_to)

    return {
        # After sales returns; sales_returns says how much they took off.
        'revenue': round(revenue),
        'sales_returns': round(sales_returns),
        'cost_of_goods_sold': round(cogs),
        'expenses': round(expenses + salaries),
        'service_expenses': round(service_expenses),
        'supplier_credits': round(supplier_credits),
        'sales_tax': round(sales_tax),
        'profit': round(revenue - cogs - expenses - salaries - service_expenses
                        + supplier_credits),
    }
