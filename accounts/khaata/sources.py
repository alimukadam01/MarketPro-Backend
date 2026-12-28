"""
khaata.SOURCES: the documents a khaata is built from (khaata engine plan,
section 3). Replaces settlement.PARTY_SPEC.

Each source is one document model on one side, reached through the role it
names and that role's person. The engine (accounts.settlement) reads every
source on a side the same way: the document's total less its own payments is
a debt, dated on its issue date; more than its total is the person's credit.

ROLES lists the roles a person can hold, by kind. Each role model says its
own side (root.models.PartyRole.SIDE).

Models are named by label and looked up on use, so this module imports none
at load time.
"""
from dataclasses import dataclass

from django.apps import apps

from .types import PAYABLE, RECEIVABLE


@dataclass(frozen=True)
class Source:
    name: str              # 'sales_invoice'; Entry.source on the khaata
    side: str              # receivable | payable
    model_label: str       # the document model
    role: str              # the document's foreign key to its role, and that role's kind
    prefix: str            # the ledger walk's key for a document ('s12')
    label: str             # one document, on the khaata
    receipt_label: str     # one of its own payments, on the khaata
    receipt_model_label: str
    receipt_link: str      # the receipt's foreign key to the document
    document_payment: str  # the transaction type that pays one document
    has_returns: bool = False  # sales returns pay its documents (fix plan 6.1)

    @property
    def model(self):
        return apps.get_model(self.model_label)

    @property
    def receipt_model(self):
        return apps.get_model(self.receipt_model_label)

    @property
    def person_path(self):
        """The lookup from a document to its person's id."""
        return f'{self.role}__person_id'


SOURCES = (
    Source(
        name='sales_invoice', side=RECEIVABLE, model_label='sales.SalesInvoice',
        role='customer', prefix='s', label='Sales invoice',
        receipt_label='Payment received', receipt_model_label='sales.SalesReceipt',
        receipt_link='sales_invoice', document_payment='sale_payment',
        has_returns=True,
    ),
    Source(
        name='purchase_invoice', side=PAYABLE, model_label='sales.PurchaseInvoice',
        role='supplier', prefix='p', label='Purchase invoice',
        receipt_label='Payment made', receipt_model_label='sales.PurchaseReceipt',
        receipt_link='purchase_invoice', document_payment='purchase_payment',
    ),
    # What the business owes a worker for a job (Services plan, Phase I).
    # Only a Completed one is a debt; its own payments are ServicePurchaseReceipts.
    Source(
        name='service_purchase_invoice', side=PAYABLE,
        model_label='services.ServicePurchaseInvoice',
        role='worker', prefix='w', label='Service invoice',
        receipt_label='Payment made', receipt_model_label='services.ServicePurchaseReceipt',
        receipt_link='invoice', document_payment='service_purchase_payment',
    ),
)

# The roles a person can hold. Each role model carries KIND, LABEL and SIDE.
ROLES = {
    'customer': 'root.Customer',
    'supplier': 'root.Supplier',
    'worker': 'root.Worker',
}


def sources_on(side):
    return [source for source in SOURCES if source.side == side]


def source_named(name):
    return next(source for source in SOURCES if source.name == name)


def source_of(document):
    """The source a document instance belongs to."""
    label = document._meta.label
    return next(source for source in SOURCES if source.model_label == label)


def role_model(kind):
    return apps.get_model(ROLES[kind])


def role_side(kind):
    return role_model(kind).SIDE


def role_on(side):
    """The role kinds whose documents sit on this side."""
    return [kind for kind in ROLES if role_side(kind) == side]
