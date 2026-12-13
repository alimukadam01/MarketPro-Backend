"""
khaata.TYPES: what each khaata transaction type does (khaata engine plan,
section 3). Replaces Transaction.PARTY_EFFECTS.

A type's SIDE decides where its line goes, not the role it came from:

    side     receivable (they owe you) | payable (you owe them)
    effect   settles  takes debt off the side (jama): payments, credit notes,
                      recoveries, set-offs
             adds     puts debt on the side (naam): refunds paid out, debit
                      notes, loans
    kind     the entry it makes on the khaata (settlement.LABELS)
    owner    who may record it: 'person' (anyone, whatever roles they hold)
             or a role kind ('customer', 'supplier'), whose PartyPayment
             names that role

Document payments (a sale or purchase payment) are not here: they name their
document, so they reach the khaata through it (khaata.sources).

Pure data: accounts.models imports this module.
"""
from collections import namedtuple

RECEIVABLE = 'receivable'
PAYABLE = 'payable'
SIDES = (RECEIVABLE, PAYABLE)
OTHER_SIDE = {RECEIVABLE: PAYABLE, PAYABLE: RECEIVABLE}

PERSON = 'person'

KhaataType = namedtuple('KhaataType', 'side effect kind owner')

TYPES = {
    # Money that belongs to the person: it clears the side's oldest open
    # debts first, from any role (plan, R3, R5).
    'payment_received':       KhaataType(RECEIVABLE, 'settles', 'payment', PERSON),
    'payment_made':           KhaataType(PAYABLE, 'settles', 'payment', PERSON),
    # Notes and refunds belong to the role they are written for.
    'customer_credit_note':   KhaataType(RECEIVABLE, 'settles', 'credit_note', 'customer'),
    'customer_debit_note':    KhaataType(RECEIVABLE, 'adds', 'debit_note', 'customer'),
    'sales_return_refund':    KhaataType(RECEIVABLE, 'adds', 'refund', 'customer'),
    'supplier_credit_note':   KhaataType(PAYABLE, 'settles', 'credit_note', 'supplier'),
    'supplier_debit_note':    KhaataType(PAYABLE, 'adds', 'debit_note', 'supplier'),
    'purchase_return_refund': KhaataType(PAYABLE, 'adds', 'refund', 'supplier'),
    # Loans and set-offs name only the person: anyone can lend or borrow
    # (register #28).
    'loan_given':             KhaataType(RECEIVABLE, 'adds', 'loan_given', PERSON),
    'loan_recovered':         KhaataType(RECEIVABLE, 'settles', 'loan_recovered', PERSON),
    'set_off_receivable':     KhaataType(RECEIVABLE, 'settles', 'set_off', PERSON),
    'loan_received':          KhaataType(PAYABLE, 'adds', 'loan_received', PERSON),
    'loan_repayment':         KhaataType(PAYABLE, 'settles', 'loan_repayment', PERSON),
    'set_off_payable':        KhaataType(PAYABLE, 'settles', 'set_off', PERSON),
}

# The two on-account payment codes before the person payments replaced them
# (accounts migration 0013 renames every stored row). Old audit events still
# carry them, so their labels are kept where audit history is shown.
RENAMED = {
    'customer_receipt': 'payment_received',
    'supplier_payment': 'payment_made',
}

# The person payment on each side.
PERSON_PAYMENT = {RECEIVABLE: 'payment_received', PAYABLE: 'payment_made'}


def types_where(side=None, effect=None, kind=None, owner=None):
    """The TYPES codes matching every filter given, in TYPES order."""
    return [
        code for code, spec in TYPES.items()
        if (side is None or spec.side == side)
        and (effect is None or spec.effect == effect)
        and (kind is None or spec.kind == kind)
        and (owner is None or spec.owner == owner)
    ]
