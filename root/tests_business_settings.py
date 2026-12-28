"""
Invoice personalization (plans/invoice-personalization.md).

The business's invoice look and terms. Presentation only: these tests also
prove that nothing about an invoice is written or changed (ground rule 0.1).
"""
import datetime
import os
import tempfile
from datetime import date
from io import BytesIO
from unittest.mock import patch

from django.apps import apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from core.models import User
from root.models import (
    Business, City, Customer, Employee, EmployeeAccess, InvoiceSettings, InvoiceTerms,
)
from root.business_settings import (
    branding_for, contrast_ratio, impact, is_readable_color, terms_for,
    terms_range,
)
from audit.models import AuditEvent
from root.models import WALK_IN_CUSTOMER_NAME
from root.moments import local_day
from sales.models import SalesInvoice, SalesReceipt
from sales.serializers import GenerateInvoiceSerializer
# A base with no tests of its own: it makes invoices through the API.
from sales.tests_returns import FAR_FUTURE, NO_DISCOUNT, NO_TAX, TEN_PERCENT, ReturnsFixture


def karachi(y, m, d, hh=12, mm=0):
    return timezone.make_aware(datetime.datetime(y, m, d, hh, mm))


class BusinessFixture:

    @classmethod
    def make(cls, email='owner@example.com', name='Urban Paints'):
        user = User.objects.create_user(email=email, password='pw')
        business = Business.objects.create(
            name=name, owner=user, phone='0300', is_active=True)
        return user, business

    @classmethod
    def setUpTestData(cls):
        cls.user, cls.business = cls.make()
        city = City.objects.create(name='Karachi', postal_code='74000')
        cls.customer = Customer.objects.create(
            business=cls.business, name='Amir', city=city)

    def invoice(self, when, business=None, customer=None):
        return SalesInvoice.objects.create(
            business=business or self.business,
            customer=customer or self.customer,
            created_by=self.user, date_issued=when)

    def version(self, day, text, business=None):
        return InvoiceTerms.objects.create(
            business=business or self.business, applies_from=day, text=text)


class TermsByDateTests(BusinessFixture, TestCase):
    """Plan 3.3: the version with the latest applies_from on or before the
    invoice's Karachi date; none before the first version."""

    def setUp(self):
        self.v1 = self.version(date(2025, 1, 1), 'Goods once sold are not returnable.')
        self.v2 = self.version(date(2026, 7, 1), 'Returns within 7 days with receipt.')
        self.v3 = self.version(date(2027, 2, 1), 'Returns within 14 days. Warranty 1 year.')

    def test_the_worked_example(self):
        cases = [
            (karachi(2024, 12, 15), None),
            (karachi(2025, 3, 10), self.v1),
            (karachi(2026, 7, 1), self.v2),      # the start day counts
            (karachi(2026, 12, 27), self.v2),
            (karachi(2027, 1, 31), self.v2),     # last day before V3
            (karachi(2027, 2, 3), self.v3),
        ]
        for when, expected in cases:
            with self.subTest(when=when):
                self.assertEqual(terms_for(self.invoice(when)), expected)

    def test_the_day_is_read_in_karachi(self):
        # 00:30 on 1 Jul in Karachi is 19:30 on 30 Jun in UTC: still V2
        self.assertEqual(terms_for(self.invoice(karachi(2026, 7, 1, 0, 30))), self.v2)
        # 23:30 on 30 Jun in Karachi: the day before V2 starts
        self.assertEqual(terms_for(self.invoice(karachi(2026, 6, 30, 23, 30))), self.v1)

    def test_editing_and_deleting_a_version_moves_its_invoices(self):
        march = self.invoice(karachi(2026, 3, 10))
        self.assertEqual(terms_for(march), self.v1)
        self.v2.applies_from = date(2026, 3, 1)
        self.v2.save()
        self.assertEqual(terms_for(march), self.v2)
        self.v2.delete()
        self.assertEqual(terms_for(march), self.v1)

    def test_changing_the_invoice_date_moves_it_to_that_dates_terms(self):
        sale = self.invoice(karachi(2025, 3, 10))
        sale.date_issued = karachi(2026, 8, 1)
        sale.save()
        self.assertEqual(terms_for(sale), self.v2)

    def test_empty_text_stops_terms_from_its_date(self):
        self.version(date(2026, 10, 1), '')
        branding = branding_for(self.invoice(karachi(2026, 11, 1)))
        self.assertEqual(branding['terms'], '')

    def test_another_business_has_its_own_schedule(self):
        _, other = self.make('other@example.com', 'Other')
        city = City.objects.first()
        buyer = Customer.objects.create(business=other, name='B', city=city)
        sale = self.invoice(karachi(2026, 8, 1), business=other, customer=buyer)
        self.assertIsNone(terms_for(sale))

    def test_ranges_and_impact(self):
        self.assertEqual(terms_range(self.v1), (date(2025, 1, 1), date(2026, 6, 30)))
        self.assertEqual(terms_range(self.v3), (date(2027, 2, 1), None))
        for when in (karachi(2025, 5, 1), karachi(2026, 6, 30, 23, 30),
                     karachi(2026, 7, 1, 0, 30), karachi(2027, 3, 1)):
            self.invoice(when)
        self.assertEqual(impact(self.business.id, date(2025, 1, 1))['invoice_count'], 2)
        # a new version on 1 Jun 2026 would cover 1 Jun - 30 Jun
        proposed = impact(self.business.id, date(2026, 6, 1))
        self.assertEqual((proposed['start'], proposed['end'], proposed['invoice_count']),
                         (date(2026, 6, 1), date(2026, 6, 30), 1))
        # editing V2 itself leaves V2 out when finding its end
        edited = impact(self.business.id, date(2026, 7, 1), exclude_id=self.v2.id)
        self.assertEqual((edited['end'], edited['invoice_count']), (date(2027, 1, 31), 1))
        self.assertEqual(impact(self.business.id, date(2028, 1, 1))['invoice_count'], 0)


class BrandingTests(BusinessFixture, TestCase):

    def test_a_new_business_gets_settings_with_todays_look(self):
        settings_row = InvoiceSettings.objects.get(business=self.business)
        self.assertEqual((settings_row.brand_color, settings_row.show_logo), ('#7C3AED', True))

    def test_an_untouched_business_prints_the_defaults_and_no_terms(self):
        InvoiceSettings.objects.filter(business=self.business).delete()
        branding = branding_for(self.invoice(karachi(2026, 8, 1)))
        self.assertEqual(branding, {
            'brand_color': '#7C3AED', 'show_logo': True, 'logo_data': None, 'terms': '',
            'terms_ur': '',
        })
        # printing does not create the settings row
        self.assertFalse(InvoiceSettings.objects.filter(business=self.business).exists())

    def test_settings_show_on_the_branding(self):
        InvoiceSettings.objects.filter(business=self.business).update(
            brand_color='#0F766E', show_logo=False)
        self.version(date(2025, 1, 1), 'No returns.')
        branding = branding_for(SalesInvoice.objects.get(
            pk=self.invoice(karachi(2026, 8, 1)).pk))
        self.assertEqual((branding['brand_color'], branding['show_logo'], branding['terms']),
                         ('#0F766E', False, 'No returns.'))
        self.assertEqual(branding['terms_ur'], '')

    def test_urdu_terms_print_beside_the_english(self):
        """Owner, 2026-12-28: each version may carry Urdu terms too; the
        invoice's date picks the version for both languages."""
        InvoiceTerms.objects.create(business=self.business, applies_from=date(2025, 1, 1),
                                    text='No returns.', text_ur='واپسی نہیں ہوگی۔')
        InvoiceTerms.objects.create(business=self.business, applies_from=date(2026, 9, 1),
                                    text='', text_ur='صرف اردو۔')
        early = branding_for(self.invoice(karachi(2026, 8, 1)))
        late = branding_for(self.invoice(karachi(2026, 9, 2)))
        self.assertEqual((early['terms'], early['terms_ur']), ('No returns.', 'واپسی نہیں ہوگی۔'))
        self.assertEqual((late['terms'], late['terms_ur']), ('', 'صرف اردو۔'))

    def test_contrast(self):
        self.assertAlmostEqual(contrast_ratio('#FFFFFF'), 1.0)
        self.assertAlmostEqual(contrast_ratio('#000000'), 21.0)
        self.assertTrue(is_readable_color('#7C3AED'))   # today's violet
        self.assertFalse(is_readable_color('#FDE047'))  # light yellow
        self.assertFalse(is_readable_color('7C3AED'))
        self.assertFalse(is_readable_color('#7C3AEZ'))


# Uploads go to a temporary folder, never to the live S3 bucket (USE_S3=true
# locally switches STORAGES on its own, so MEDIA_ROOT alone is not enough).
local_files = override_settings(
    MEDIA_ROOT=tempfile.mkdtemp(),
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    },
)


def an_image(fmt='PNG', size=(10, 10), name=None):
    buffer = BytesIO()
    Image.new('RGB', size, (20, 120, 200)).save(buffer, format=fmt)
    extension = {'PNG': 'png', 'JPEG': 'jpg', 'GIF': 'gif', 'WEBP': 'webp'}[fmt]
    return SimpleUploadedFile(name or f'logo.{extension}', buffer.getvalue(),
                              content_type=f'image/{extension}')


@local_files
class SettingsAPITests(BusinessFixture, TestCase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.viewer = cls.employee('viewer@example.com', {'view': True})
        cls.editor = cls.employee('editor@example.com', {'view': True, 'edit': True})
        cls.nobody = cls.employee('nobody@example.com', {})
        cls.backlog = cls.employee('backlog@example.com', {'view': True, 'edit': True},
                                   role='backlog')
        cls.other_owner, cls.other = cls.make('other@example.com', 'Other Shop')

    @classmethod
    def employee(cls, email, rights, role='employee'):
        user = User.objects.create_user(email=email, password='pw', role=role)
        employee = Employee.objects.create(user=user, business=cls.business,
                                           created_by=cls.user)
        EmployeeAccess.objects.update_or_create(
            employee=employee, defaults={'permissions': {'business_settings': rights}})
        return user

    def as_(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def test_owner_reads_and_edits_everything(self):
        owner = self.as_(self.user)
        got = owner.get('/business-settings/')
        self.assertEqual(got.status_code, 200, got.content)
        self.assertEqual((got.data['name'], got.data['brand_color'], got.data['can_edit']),
                         ('Urban Paints', '#7C3AED', True))
        response = owner.patch('/business-settings/', {
            'name': ' Urban Paints & Co ', 'phone': '0321', 'address': 'Shop 4',
            'brand_color': '#0f766e', 'show_logo': False,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.business.refresh_from_db()
        settings_row = InvoiceSettings.objects.get(business=self.business)
        self.assertEqual((self.business.name, self.business.phone, self.business.address),
                         ('Urban Paints & Co', '0321', 'Shop 4'))
        self.assertEqual((settings_row.brand_color, settings_row.show_logo), ('#0F766E', False))

    def test_only_the_owner_gets_in(self):
        # Owner only (2026-12-28): an employee is refused even when an old
        # permissions row still says business_settings view/edit.
        for user in (self.editor, self.viewer, self.nobody, self.backlog):
            with self.subTest(user=user.email):
                client = self.as_(user)
                self.assertEqual(client.get('/business-settings/').status_code, 403)
                self.assertEqual(client.patch('/business-settings/', {'address': 'x'},
                                              format='json').status_code, 403)
                self.assertEqual(client.get('/business-settings/terms/').status_code, 403)
                self.assertEqual(client.post('/business-settings/terms/', {
                    'applies_from': '2026-01-01', 'text': 'x'}, format='json').status_code, 403)
                self.assertEqual(client.get('/business-settings/terms/impact/',
                                            {'applies_from': '2026-01-01'}).status_code, 403)
        self.assertNotIn('business_settings', EmployeeAccess.all_modules)

    def test_each_business_sees_only_its_own(self):
        self.version(date(2025, 1, 1), 'Ours.')
        other = self.as_(self.other_owner)
        self.assertEqual(other.get('/business-settings/').data['name'], 'Other Shop')
        self.assertEqual(other.get('/business-settings/terms/').data, [])
        ours = InvoiceTerms.objects.get(business=self.business)
        self.assertEqual(other.patch(f'/business-settings/terms/{ours.id}/', {'text': 'x'},
                                     format='json').status_code, 404)
        other.patch('/business-settings/', {'brand_color': '#000000'}, format='json')
        self.assertEqual(InvoiceSettings.objects.get(business=self.business).brand_color,
                         '#7C3AED')

    def test_bad_values_are_refused(self):
        owner = self.as_(self.user)
        for body in ({'brand_color': '#FDE047'}, {'brand_color': 'violet'},
                     {'name': '  '}, {'phone': ''}):
            with self.subTest(body=body):
                self.assertEqual(owner.patch('/business-settings/', body,
                                             format='json').status_code, 400)

    def test_logo_upload_is_checked_and_shrunk(self):
        owner = self.as_(self.user)
        for bad in (an_image('GIF'), an_image('WEBP'),
                    SimpleUploadedFile('logo.png', b'not an image', content_type='image/png')):
            with self.subTest(name=bad.name):
                self.assertEqual(owner.patch('/business-settings/', {'logo': bad},
                                             format='multipart').status_code, 400)
        response = owner.patch('/business-settings/', {'logo': an_image('PNG', (1800, 400))},
                               format='multipart')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.data['logo_data'].startswith('data:image/png;base64,'))
        # the page shows "<file name> added"; the name is the stored file's own
        self.business.refresh_from_db()
        self.assertEqual(response.data['logo_name'], os.path.basename(self.business.logo.name))
        self.assertTrue(response.data['logo_name'].endswith('.png'))
        with Image.open(self.business.logo.open('rb')) as stored:
            self.assertEqual(stored.size, (600, 133))
        response = owner.patch('/business-settings/', {'remove_logo': True}, format='json')
        self.assertEqual((response.data['has_logo'], response.data['logo_data'], response.data['logo_name']),
                         (False, None, ''))

    def test_a_big_logo_is_refused(self):
        big = SimpleUploadedFile('logo.png', b'0' * (2 * 1024 * 1024 + 1),
                                 content_type='image/png')
        self.assertEqual(self.as_(self.user).patch(
            '/business-settings/', {'logo': big}, format='multipart').status_code, 400)

    def test_the_terms_schedule(self):
        owner = self.as_(self.user)
        created = owner.post('/business-settings/terms/', {
            'applies_from': '2025-01-01', 'text': 'Goods once sold are not returnable.'},
            format='json')
        self.assertEqual(created.status_code, 201, created.content)
        later = owner.post('/business-settings/terms/', {
            'applies_from': '2026-07-01', 'text': 'Returns within 7 days.'}, format='json')
        listed = owner.get('/business-settings/terms/').data
        self.assertEqual([(v['applies_from'], v['end']) for v in listed],
                         [('2025-01-01', '2026-06-30'), ('2026-07-01', None)])
        self.assertEqual(listed[0]['created_by'], self.user.email)

        same_day = owner.post('/business-settings/terms/', {
            'applies_from': '2025-01-01', 'text': 'x'}, format='json')
        self.assertEqual(same_day.status_code, 400)
        self.assertIn('edit that version instead', str(same_day.data))
        no_date = owner.post('/business-settings/terms/', {'text': 'x'}, format='json')
        self.assertEqual(no_date.status_code, 400)
        too_long = owner.post('/business-settings/terms/', {
            'applies_from': '2027-01-01', 'text': 'x' * 1501}, format='json')
        self.assertEqual(too_long.status_code, 400)
        too_long_ur = owner.post('/business-settings/terms/', {
            'applies_from': '2027-01-01', 'text_ur': 'ا' * 1501}, format='json')
        self.assertEqual(too_long_ur.status_code, 400)
        urdu = owner.post('/business-settings/terms/', {
            'applies_from': '2027-02-01', 'text': 'Returns within 7 days.',
            'text_ur': '  ۷ دن میں واپسی۔  '}, format='json')
        self.assertEqual(urdu.status_code, 201, urdu.content)
        self.assertEqual(urdu.data['text_ur'], '۷ دن میں واپسی۔')
        self.assertEqual(owner.delete(
            f"/business-settings/terms/{urdu.data['id']}/").status_code, 204)
        moved_onto = owner.patch(f"/business-settings/terms/{later.data['id']}/", {
            'applies_from': '2025-01-01'}, format='json')
        self.assertEqual(moved_onto.status_code, 400)

        edited = owner.patch(f"/business-settings/terms/{later.data['id']}/", {
            'applies_from': '2026-08-01', 'text': 'Returns within 14 days.'}, format='json')
        self.assertEqual(edited.status_code, 200, edited.content)
        self.assertEqual(owner.delete(
            f"/business-settings/terms/{created.data['id']}/").status_code, 204)
        self.assertEqual(InvoiceTerms.objects.filter(business=self.business).count(), 1)

    def test_impact_counts_the_invoices_in_range(self):
        self.version(date(2026, 7, 1), 'V2')
        self.invoice(karachi(2026, 5, 1))
        self.invoice(karachi(2026, 6, 30, 23, 30))
        self.invoice(karachi(2026, 7, 2))
        owner = self.as_(self.user)
        got = owner.get('/business-settings/terms/impact/?applies_from=2026-06-01')
        self.assertEqual(got.status_code, 200)
        self.assertEqual((str(got.data['start']), str(got.data['end']), got.data['invoice_count']),
                         ('2026-06-01', '2026-06-30', 1))
        self.assertEqual(owner.get('/business-settings/terms/impact/?applies_from=bad').status_code, 400)
        self.assertEqual(self.as_(self.viewer).get(
            '/business-settings/terms/impact/?applies_from=2026-06-01').status_code, 403)


# -- Ground rule (plan 0.1): the feature writes nothing to an invoice and
# changes nothing the print data already sent. --------------------------------

ADDED_KEYS = {'branding', 'paid_by'}


class PrintDataBeforeTheFeature(GenerateInvoiceSerializer):
    """GenerateInvoiceSerializer exactly as it was: the same class without
    the two keys the feature adds, `branding` and `paid_by`."""

    class Meta(GenerateInvoiceSerializer.Meta):
        fields = [f for f in GenerateInvoiceSerializer.Meta.fields
                  if f not in ADDED_KEYS]


@local_files
class GroundRuleTests(ReturnsFixture):

    def setUp(self):
        super().setUp()
        self.buy("2026-06-01", 100, 500)
        walk_in = Customer.objects.get(business=self.business,
                                       person__name=WALK_IN_CUSTOMER_NAME)
        self.invoices = [
            self.sell("2026-06-02", 2, 900),
            self.sell("2026-06-03", 3, 900, discount=TEN_PERCENT),
            self.sell_with("2026-06-04", tax={"value": 17, "type": "percentage"},
                           extra_charges=[{"label": "Delivery", "amount": 500}]),
            self.sell_with("2026-06-05", tax={"value": 250, "type": "amount"},
                           discount={"value": 100, "type": "amount"}),
            self.sell("2026-06-06", 1, 900, customer=walk_in),
        ]
        paid = self.sell("2026-06-07", 4, 900)
        SalesReceipt.objects.create(sales_invoice=paid, amount=1500)
        returned = self.sell("2026-06-08", 5, 900)
        self.return_line(returned, 2, "2026-06-09")
        cancelled = self.sell("2026-06-10", 1, 900)
        self.assertEqual(self.client.post(
            f"/sales-invoices/{cancelled.id}/cancel/", {}, format="json").status_code, 200)
        self.invoices += [paid, returned, cancelled]

    def sell_with(self, day, **fields):
        number = self.number("SI")
        body = {
            "invoice_number": number, "customer": str(self.ali.id),
            "date_issued": day, "date_due": FAR_FUTURE,
            "discount": NO_DISCOUNT, "tax": NO_TAX, "extra_charges": [], "project": None,
            "items": [{"product_id": self.tin.id, "quantity": 2, "unit_price": 1200}],
        }
        body.update(fields)
        response = self.client.post("/sales-invoices/create-with-items/", body, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return SalesInvoice.objects.get(business=self.business, invoice_number=number)

    def print_data(self, invoice):
        response = self.client.get(f"/sales-invoices/{invoice.id}/print-invoice/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def set_everything(self):
        # sent the way the settings page sends it: every field as text
        response = self.client.patch('/business-settings/', {
            'name': self.business.name, 'phone': self.business.phone, 'address': '',
            'brand_color': '#0F766E', 'show_logo': 'true',
            'logo': an_image('PNG', (300, 100)),
        }, format='multipart')
        self.assertEqual(response.status_code, 200, response.content)
        for day, text in (("2026-01-01", "Old terms."), ("2026-06-05", "New terms."),
                          ("2027-01-01", "Future terms.")):
            self.assertEqual(self.client.post('/business-settings/terms/', {
                'applies_from': day, 'text': text}, format='json').status_code, 201)

    def sales_rows(self):
        return {model._meta.label: list(model.objects.order_by('pk').values())
                for model in apps.get_app_config('sales').get_models()}

    def before_the_feature(self):
        with patch('sales.views.GenerateInvoiceSerializer', PrintDataBeforeTheFeature):
            return {inv.id: self.print_data(inv) for inv in self.invoices}

    def test_with_nothing_set_print_data_is_todays_plus_branding(self):
        before = self.before_the_feature()
        for invoice in self.invoices:
            with self.subTest(invoice=invoice.invoice_number):
                now = self.print_data(invoice)
                self.assertEqual(set(now) - set(before[invoice.id]), ADDED_KEYS)
                for key in ADDED_KEYS:
                    now.pop(key)
                self.assertEqual(now, before[invoice.id])

    def test_with_everything_set_the_invoice_data_is_unchanged(self):
        """Only the business's own logo field (it now has one) may differ;
        every invoice field, line, figure and the customer are as before."""
        before = self.before_the_feature()
        self.set_everything()
        for invoice in self.invoices:
            with self.subTest(invoice=invoice.invoice_number):
                now = self.print_data(invoice)
                self.assertEqual(set(now) - set(before[invoice.id]), ADDED_KEYS)
                for key in ADDED_KEYS:
                    now.pop(key)
                self.assertTrue(now['business'].pop('logo'))
                self.assertIsNone(before[invoice.id]['business'].pop('logo'))
                self.assertEqual(now, before[invoice.id])

    def test_branding_carries_the_settings_and_the_dated_terms(self):
        self.set_everything()
        by_day = {str(local_day(inv.date_issued)): inv for inv in self.invoices}
        early = self.print_data(by_day["2026-06-04"])['branding']
        late = self.print_data(by_day["2026-06-05"])['branding']
        self.assertEqual((early['terms'], late['terms']), ("Old terms.", "New terms."))
        self.assertEqual((late['brand_color'], late['show_logo']), ('#0F766E', True))
        self.assertTrue(late['logo_data'].startswith('data:image/png;base64,'))

    def test_paid_by_adds_up_to_amount_paid(self):
        """Owner, 2026-12-28: show how the invoice was paid. Cleared payments
        by method (and account when its name says more), returns, and
        nothing for a cheque that has not cleared."""
        from accounts.models import MoneyAccount
        paid = self.invoices[5]
        bank = MoneyAccount.objects.create(
            business=self.business, name='Meezan Bank', type='bank')
        by_bank = SalesReceipt.objects.create(sales_invoice=paid, amount=700)
        by_bank.transaction_record.__class__.objects.filter(
            pk=by_bank.transaction_record.pk).update(
            payment_method='bank_transfer', account=bank)
        pending = SalesReceipt.objects.create(sales_invoice=paid, amount=300)
        pending.transaction_record.__class__.objects.filter(
            pk=pending.transaction_record.pk).update(
            payment_method='cheque', status='PEN')

        data = self.print_data(paid)
        self.assertEqual(data['paid_by'], [
            {'label': 'Cash', 'amount': 1500.0},
            {'label': 'Bank Transfer (Meezan Bank)', 'amount': 700.0},
        ])
        returned = self.print_data(self.invoices[6])['paid_by']
        self.assertEqual([row['label'] for row in returned], ['Returned items'])
        for invoice in self.invoices:
            with self.subTest(invoice=invoice.invoice_number):
                data = self.print_data(invoice)
                self.assertAlmostEqual(
                    sum(row['amount'] for row in data['paid_by']), data['amount_paid'])

    def test_no_setting_writes_to_sales(self):
        before = self.sales_rows()
        events = AuditEvent.objects.filter(model__startswith='sales.').count()
        self.set_everything()
        terms = list(InvoiceTerms.objects.filter(business=self.business))
        self.client.patch(f'/business-settings/terms/{terms[0].id}/', {
            'applies_from': '2025-06-01', 'text': 'Edited.'}, format='json')
        self.client.patch(f'/business-settings/terms/{terms[2].id}/', {
            'applies_from': '2026-06-01'}, format='json')
        self.client.delete(f'/business-settings/terms/{terms[1].id}/')
        self.client.get('/business-settings/terms/impact/?applies_from=2026-06-01')
        self.client.patch('/business-settings/', {
            'name': 'Renamed Paints', 'phone': '0321', 'address': 'Shop 9',
            'show_logo': False, 'remove_logo': True}, format='json')
        for invoice in self.invoices:
            self.print_data(invoice)
        self.assertEqual(self.sales_rows(), before)
        self.assertEqual(AuditEvent.objects.filter(model__startswith='sales.').count(), events)

    def test_impact_breaks_the_count_down_by_status(self):
        self.sell_with("2026-06-11", date_due="2026-06-15")          # unpaid, past due
        SalesInvoice.objects.create(business=self.business, customer=self.ali,
                                    created_by=self.user,
                                    date_issued=karachi(2026, 6, 12))  # no lines: draft
        got = self.client.get('/business-settings/terms/impact/?applies_from=2026-06-01')
        self.assertEqual(got.status_code, 200, got.content)
        self.assertEqual(got.data['invoice_count'], 10)
        self.assertEqual(got.data['by_status'],
                         {'draft': 1, 'completed': 7, 'overdue': 1, 'cancelled': 1})
