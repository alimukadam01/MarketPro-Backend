"""Invoice personalization: what a business's invoice PDF shows besides the
invoice itself (logo, colour, terms, footer).

Presentation only. Nothing here writes to an invoice. Which terms an invoice
prints is worked out when it is printed, from its date_issued, the same
"derived, never stored" rule the app uses for status and balances.
"""
import base64
import datetime
import mimetypes
import re

from .models import (
    DEFAULT_BRAND_COLOR, InvoiceSettings, InvoiceTerms,
)
from .moments import local_day


HEX_COLOR = re.compile(r'^#[0-9A-Fa-f]{6}$')
# WCAG AA for normal text, measured against the white page.
MIN_CONTRAST = 4.5
LOGO_TYPES = {'image/png', 'image/jpeg'}


# ---------------------------------------------------------------------------
# Colour
# ---------------------------------------------------------------------------

def _luminance(hex_color):
    def channel(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast_ratio(hex_color):
    """Contrast of a #RRGGBB colour against white (1 to 21)."""
    return (1.0 + 0.05) / (_luminance(hex_color) + 0.05)


def is_readable_color(hex_color):
    return bool(HEX_COLOR.match(hex_color or '')) and \
        contrast_ratio(hex_color) >= MIN_CONTRAST


# ---------------------------------------------------------------------------
# Terms by date (plan 3.3)
# ---------------------------------------------------------------------------

def invoice_day(invoice):
    """The Karachi date an invoice is dated, as the rest of the app reads it."""
    return local_day(invoice.date_issued)


def terms_on(business_id, day, versions=None):
    """The terms version that applies on `day`: the one with the latest
    applies_from on or before it, or None when none has started yet.
    `versions` (sorted by applies_from) saves the query when given."""
    if versions is not None:
        current = None
        for version in versions:
            if version.applies_from <= day:
                current = version
            else:
                break
        return current
    return (InvoiceTerms.objects
            .filter(business_id=business_id, applies_from__lte=day)
            .order_by('-applies_from')
            .first())


def terms_for(invoice):
    return terms_on(invoice.business_id, invoice_day(invoice))


def range_from(business_id, applies_from, exclude_id=None):
    """(start, end) of the days a version starting on `applies_from` would
    cover: up to the day before the next version, or open-ended (end=None).
    `exclude_id` leaves out the version being edited."""
    later = InvoiceTerms.objects.filter(
        business_id=business_id, applies_from__gt=applies_from)
    if exclude_id is not None:
        later = later.exclude(pk=exclude_id)
    following = later.order_by('applies_from').first()
    end = following.applies_from - datetime.timedelta(days=1) if following else None
    return applies_from, end


def terms_range(version):
    return range_from(version.business_id, version.applies_from, version.pk)


def _invoices_dated(business_id, start, end):
    from sales.models import SalesInvoice

    invoices = SalesInvoice.objects.filter(
        business_id=business_id, date_issued__date__gte=start)
    if end is not None:
        invoices = invoices.filter(date_issued__date__lte=end)
    return invoices


def invoices_in_range(business_id, start, end):
    """How many of the business's sales invoices are dated start..end
    (Karachi dates, inclusive; end=None means no end). Read only."""
    return _invoices_dated(business_id, start, end).count()


def invoices_by_status(business_id, start, end):
    """Those invoices by the status a person sees: {draft, completed,
    overdue, cancelled}. Every invoice prints the terms of its date, whatever
    its status. Split the way the Sales list's status filter splits them
    (sales/filters.py filter_status), so the numbers match that list."""
    from django.db.models import Count
    from django.utils import timezone
    from accounts.settlement import attach_settlement

    invoices = _invoices_dated(business_id, start, end)
    stored = dict(invoices.values_list('status').annotate(n=Count('id')))
    candidates = list(
        invoices.filter(status='C', date_due__lt=timezone.localdate())
        .prefetch_related('payment_receipts__transaction_record', 'invoice_items'))
    attach_settlement(candidates)
    overdue = sum(1 for invoice in candidates if invoice.is_overdue)
    by_status = {
        'draft': stored.get('D', 0),
        'completed': stored.get('C', 0) - overdue,
        'overdue': overdue,
        'cancelled': stored.get('X', 0),
    }
    # any older stored code outside these, so the parts always add up
    other = sum(stored.values()) - sum(by_status.values())
    if other:
        by_status['other'] = other
    return by_status


def impact(business_id, applies_from, exclude_id=None):
    """What saving a version from `applies_from` reaches, for the confirm
    message: {start, end, invoice_count, by_status}. Nothing is written."""
    start, end = range_from(business_id, applies_from, exclude_id)
    by_status = invoices_by_status(business_id, start, end)
    return {
        'start': start,
        'end': end,
        'invoice_count': invoices_in_range(business_id, start, end),
        'by_status': by_status,
    }


# ---------------------------------------------------------------------------
# Logo
# ---------------------------------------------------------------------------

def logo_data_uri(business):
    """The business logo as a data: URI, so the browser can draw it into the
    PDF without fetching from S3. None when there is no readable logo."""
    if not business.logo:
        return None
    mime = mimetypes.guess_type(business.logo.name)[0]
    if mime not in LOGO_TYPES:
        return None
    try:
        with business.logo.open('rb') as handle:
            data = handle.read()
    except Exception as error:
        print(error)
        return None
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


# ---------------------------------------------------------------------------
# What the print data gains
# ---------------------------------------------------------------------------

def branding_for(invoice):
    """The `branding` key added to an invoice's print data. Reads only: a
    business without settings yet gets the defaults (today's look)."""
    business = invoice.business
    settings_row = InvoiceSettings.objects.filter(business_id=business.id).first()
    brand_color = settings_row.brand_color if settings_row else DEFAULT_BRAND_COLOR
    show_logo = settings_row.show_logo if settings_row else True

    terms = terms_for(invoice)
    return {
        'brand_color': brand_color,
        'show_logo': show_logo,
        'logo_data': logo_data_uri(business) if show_logo else None,
        'terms': terms.text if terms and terms.text else '',
        'terms_ur': terms.text_ur if terms and terms.text_ur else '',
    }

def paid_by(invoice):
    """How the invoice's Amount Paid came in, for the printed invoice (owner,
    2026-12-28: "show payment method too in invoice"). Reads only, and the
    amounts add up to amount_paid, piece by piece:

    - its own cleared payments, by payment method (plus the money account when
      its name says more, e.g. "Bank Transfer (Meezan Bank)"). A pending or
      bounced cheque pays nothing off (receipts_paid), so it is left out here;
    - what its returns credited;
    - advance or credit the khaata settled onto it (pool_applied).
    """
    from accounts.models import Transaction
    method_labels = dict(Transaction.PAYMENT_METHOD_CHOICES)

    totals = {}
    receipts = (invoice.payment_receipts
                .select_related('transaction_record__account')
                .order_by('created_at', 'id'))
    for receipt in receipts:
        transaction = getattr(receipt, 'transaction_record', None)
        if transaction and transaction.status != 'C':
            continue
        method = transaction.payment_method if transaction else None
        label = method_labels.get(method, method) if method else 'Other'
        account = transaction.account.name if transaction and transaction.account_id else ''
        if account and account.strip().lower() != label.lower():
            label = f'{label} ({account.strip()})'
        totals[label] = totals.get(label, 0) + (receipt.amount or 0)

    rows = [{'label': label, 'amount': amount}
            for label, amount in totals.items() if amount]
    if invoice.returns_credited:
        rows.append({'label': 'Returned items', 'amount': invoice.returns_credited})
    if invoice.pool_applied:
        rows.append({'label': 'Advance / credit', 'amount': invoice.pool_applied})
    return rows
