"""
The backlog data entry pipeline (plans/backlog-data-entry.md, M1-M7).

Requests carry a real JWT (audit/tests.py explains why), and uploaded files
go to a temporary MEDIA_ROOT.
"""
from root.moments import local_day, new_moment
import io
import shutil
import tempfile
import zipfile
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from inventory.models import InventoryCostEntry, InventoryItem
from root.models import (
    Business, BusinessConfig, City, Customer, Employee, EmployeeAccess, Location, Person, Product,
    ProductVariant, Supplier, Unit,
)
from sales.models import InvoiceImage, PurchaseInvoice, ReturnedItem, SalesInvoice, SalesInvoiceItem
from .metrics import person_metrics
from .models import (
    BacklogEntry, BacklogNewRecord, BacklogOutput, BacklogReview, GlossaryEntry, GlossarySuggestion,
    UploadBatch,
)

User = get_user_model()
MEDIA = tempfile.mkdtemp(prefix='backlog-tests-')


def png(color='white'):
    buffer = io.BytesIO()
    Image.new('RGB', (8, 8), color).save(buffer, 'PNG')
    return buffer.getvalue()


def upload(name, data):
    from django.core.files.uploadedfile import SimpleUploadedFile
    return SimpleUploadedFile(name, data)


def client_for(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'JWT {AccessToken.for_user(user)}')
    return client


@override_settings(MEDIA_ROOT=MEDIA)
class BacklogFixture(TestCase):

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(email='bl-owner@example.com', password='pw-for-tests')
        cls.business = Business.objects.create(name='Backlog Paints', owner=cls.owner,
                                               phone='03001234567', is_active=True)
        BusinessConfig.objects.create(business=cls.business, accounting=True)
        cls.city = City.objects.create(name='Sukkur', postal_code='65200')
        cls.customer = Customer.objects.create(business=cls.business, name='Hassan Builders', city=cls.city)
        cls.supplier = Supplier.objects.create(business=cls.business, name='Jotun')
        cls.unit = Unit.objects.create(name='Tin', abv='Tin')
        cls.shop = Location.objects.create(business=cls.business, name='Shop', address='-', is_default=True)
        cls.paint = Product.objects.create(business=cls.business, name='Weather Emulsion', unit=cls.unit)
        cls.white = ProductVariant.objects.create(base=cls.paint, name='Sweet White', sku='BL-1')
        cls.stock = InventoryItem.objects.create(
            business=cls.business, inventory=cls.business.inventory_glance, product=cls.white,
            quantity=50, quantity_on_hand=50, unit_price=2150, unit_cost=1800)
        # Counted long ago: a backlog bill takes only a counted item
        # (plans/stock-count-fixes.md 7), and these bills are later. Set
        # directly, as StockCountTests does, so no count row is written.
        InventoryItem.objects.filter(pk=cls.stock.pk).update(stock_counted_at=new_moment(date(2020, 1, 1)))
        cls.stock.refresh_from_db()
        cls.typist = cls._entry_user('typist@example.com')
        cls.second = cls._entry_user('second@example.com')

    @classmethod
    def _entry_user(cls, email):
        user = User.objects.create_user(email=email, password='pw-for-tests', role=User.BACKLOG)
        employee = Employee.objects.create(user=user, business=cls.business, created_by=cls.owner)
        EmployeeAccess.objects.create(employee=employee, permissions={})
        return user

    def entry(self, type='sales_invoice', **extra):
        from django.core.files.base import ContentFile
        return BacklogEntry.objects.create(
            business=self.business, type=type, created_by=self.owner,
            image=ContentFile(png(), name='page.png'), **extra)

    def claimed(self, user=None, **extra):
        entry = self.entry(**extra)
        response = client_for(user or self.typist).post(f'/backlog-work/{entry.id}/claim/')
        self.assertEqual(response.status_code, 200, response.content)
        entry.refresh_from_db()
        return entry

    def sale_payload(self, quantity=4, price=2150, number='1427'):
        return {'invoice_number': number, 'customer': self.customer.id,
                'date_issued': timezone.now().isoformat(),
                'items': [{'product_id': self.white.id, 'quantity': quantity, 'unit_price': price}]}


class UploadTests(BacklogFixture):

    def post(self, files, **fields):
        data = {'type': 'sales_invoice', 'book_label': 'Sales 2019 Vol 3', 'files': files, **fields}
        return client_for(self.owner).post('/backlog-batches/', data, format='multipart')

    def test_photos_each_become_a_pending_page(self):
        response = self.post([upload('a.png', png()), upload('b.png', png('red'))],
                             is_daily='true', priority='high', notes='Pages 40-52 are returns')
        self.assertEqual(response.status_code, 201, response.content)
        batch = UploadBatch.objects.get()
        entries = BacklogEntry.objects.filter(batch=batch)
        self.assertEqual(entries.count(), 2)
        self.assertTrue(all(e.status == 'pending' and e.is_daily and e.priority == 'high'
                            and e.book_label == 'Sales 2019 Vol 3' for e in entries))

    def test_a_zip_gives_its_images_only(self):
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, 'w') as nested:
            nested.writestr('x.png', png())
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as zipped:
            zipped.writestr('Book/p1.png', png())
            zipped.writestr('../../escape.png', png('blue'))
            zipped.writestr('notes.pdf', b'%PDF-1.4 not an image')
            zipped.writestr('inner.zip', inner.getvalue())
            zipped.writestr('Book/', b'')
        response = self.post([upload('book.zip', archive.getvalue())])
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['pages'], 2)
        self.assertEqual(response.json()['skipped'], 2)
        names = sorted(e.image.name.split('/')[-1].split('_')[0].split('.')[0]
                       for e in BacklogEntry.objects.all())
        self.assertEqual(names, ['escape', 'p1'])
        # The zip is unpacked, never stored.
        self.assertFalse(any(e.image.name.endswith('.zip') for e in BacklogEntry.objects.all()))

    def test_nothing_usable_is_refused(self):
        response = self.post([upload('a.txt', b'hello')])
        self.assertEqual(response.status_code, 400)
        self.assertFalse(BacklogEntry.objects.exists())

    def test_an_oversized_zip_is_refused(self):
        from backlog import uploads
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as zipped:
            for n in range(5):
                zipped.writestr(f'p{n}.png', png())
        original = uploads.MAX_ZIP_ENTRIES
        uploads.MAX_ZIP_ENTRIES = 3
        try:
            response = self.post([upload('big.zip', archive.getvalue())])
        finally:
            uploads.MAX_ZIP_ENTRIES = original
        self.assertEqual(response.status_code, 400)

    def test_data_entry_cannot_upload(self):
        response = client_for(self.typist).post('/backlog-batches/', {'type': 'sales_invoice'})
        self.assertEqual(response.status_code, 403)


class QueueAndClaimTests(BacklogFixture):

    def test_one_page_one_person(self):
        entry = self.entry()
        first = client_for(self.typist).post(f'/backlog-work/{entry.id}/claim/')
        second = client_for(self.second).post(f'/backlog-work/{entry.id}/claim/')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 409)
        entry.refresh_from_db()
        self.assertEqual((entry.status, entry.claimed_by), ('in_progress', self.typist))

    def test_one_open_page_at_a_time(self):
        self.claimed()
        other = self.entry()
        self.assertEqual(client_for(self.typist).post(f'/backlog-work/{other.id}/claim/').status_code, 409)

    def test_the_queue_order(self):
        old = self.entry()
        daily = self.entry(is_daily=True)
        sent_back = self.entry(rejection_count=1, review_note='Line 2 is 12')
        high = self.entry(priority='high')
        purchase = self.entry(type='purchase_invoice')
        stock = self.entry(type='stock_list')
        daily_purchase = self.entry(type='purchase_invoice', is_daily=True)
        mine = self.claimed()
        items = client_for(self.typist).get('/backlog-work/queue/').json()['items']
        # The page in hand; then stock lists, purchases, sales; within a type
        # sent back, today's, high, oldest.
        self.assertEqual([row['id'] for row in items],
                         [mine.id, stock.id, daily_purchase.id, purchase.id,
                          sent_back.id, daily.id, high.id, old.id])
        self.assertTrue(items[0]['mine'])
        owner_list = client_for(self.owner).get('/backlog-entries/').json()
        rows = owner_list['results'] if isinstance(owner_list, dict) else owner_list
        self.assertEqual([row['type'] for row in rows][:4],
                         ['stock_list', 'purchase_invoice', 'purchase_invoice', 'sales_invoice'])

    def test_the_queue_for_one_type(self):
        """?type= narrows the pool to what the person chose to work on; their
        own open page stays first whatever its type (BUGS #002)."""
        sale = self.entry()
        purchase = self.entry(type='purchase_invoice')
        stock = self.entry(type='stock_list')
        mine = self.claimed(type='purchase_invoice')
        client = client_for(self.typist)

        body = client.get('/backlog-work/queue/', {'type': 'sales_invoice'}).json()
        self.assertEqual([row['id'] for row in body['items']], [mine.id, sale.id])
        self.assertEqual(body['type_order'], ['stock_list', 'purchase_invoice', 'sales_invoice'])
        self.assertEqual(body['totals']['waiting_by_type'],
                         {'stock_list': 1, 'purchase_invoice': 1, 'sales_invoice': 1})
        self.assertEqual(body['totals']['waiting'], 3)

        stocked = client.get('/backlog-work/queue/', {'type': 'stock_list'}).json()['items']
        self.assertEqual([row['id'] for row in stocked], [mine.id, stock.id])
        everything = client.get('/backlog-work/queue/').json()['items']
        self.assertEqual([row['id'] for row in everything], [mine.id, stock.id, purchase.id, sale.id])
        self.assertEqual(client.get('/backlog-work/queue/', {'type': 'payment'}).status_code, 400)

    def test_a_daily_page_is_due_the_next_working_day(self):
        from datetime import date
        from .metrics import next_working_day_end
        # Friday is the day off: Thursday's pages are due Saturday.
        self.assertEqual(next_working_day_end(date(2026, 10, 22)), date(2026, 10, 24))
        self.assertEqual(next_working_day_end(date(2026, 10, 24)), date(2026, 10, 25))
        self.assertEqual(next_working_day_end(date(2026, 10, 25)), date(2026, 10, 26))

    def test_someone_elses_page_is_closed(self):
        entry = self.claimed(user=self.second)
        client = client_for(self.typist)
        self.assertEqual(client.get(f'/backlog-work/{entry.id}/').status_code, 403)
        self.assertEqual(client.post(f'/backlog-work/{entry.id}/sales-invoice/', self.sale_payload(),
                                     format='json').status_code, 403)

    def test_release_and_cant_read(self):
        entry = self.claimed()
        client = client_for(self.typist)
        self.assertEqual(client.post(f'/backlog-work/{entry.id}/release/').status_code, 200)
        entry.refresh_from_db()
        self.assertEqual((entry.status, entry.claimed_by), ('pending', None))
        entry = self.claimed()
        self.assertEqual(client.post(f'/backlog-work/{entry.id}/cant-read/', {}).status_code, 400)
        client.post(f'/backlog-work/{entry.id}/cant-read/', {'note': 'Bottom half cut off'}, format='json')
        entry.refresh_from_db()
        self.assertEqual((entry.status, entry.cant_read_note), ('cant_read', 'Bottom half cut off'))


class VisibilityTests(BacklogFixture):

    FIGURES = {'quantity_on_hand', 'unit_cost', 'unit_price', 'balance', 'stock', 'total_sales'}

    def test_lookups_carry_names_only(self):
        client = client_for(self.typist)
        for kind in ('variants', 'products', 'customers', 'suppliers', 'accounts', 'units',
                     'locations', 'attributes', 'projects'):
            with self.subTest(kind):
                response = client.get(f'/backlog-work/lookup/{kind}/', {'q': ''})
                self.assertEqual(response.status_code, 200)
                for row in response.json():
                    self.assertFalse(set(row) & self.FIGURES, row)
                    # product / product_name: a variant's product, so a stock page
                    # can offer to add variants to it - an id and a name.
                    # extra_fields: the fields its invoice lines ask for - names and
                    # types, no figures (plans/product-extra-fields.md).
                    # name: a customer's name without the phone its label carries.
                    # keywords: a SKU or product code to search by.
                    self.assertLessEqual(set(row), {'id', 'label', 'unit', 'type', 'is_default',
                                                    'product', 'product_name', 'extra_fields', 'name',
                                                    'keywords'})
                    for field in row.get('extra_fields', []):
                        self.assertLessEqual(set(field), {'id', 'label', 'key', 'field_type',
                                                          'applies_to', 'required'})
        # On a sales page, whether a product is in stock - yes or no, no figure.
        stocked = client.get('/backlog-work/lookup/variants/', {'q': 'emulsion', 'stock': '1'}).json()
        self.assertEqual([(row['id'], row['in_stock']) for row in stocked], [(self.white.id, True)])
        InventoryItem.objects.filter(pk=self.stock.pk).update(quantity_on_hand=0)
        stocked = client.get('/backlog-work/lookup/variants/', {'q': 'emulsion', 'stock': '1'}).json()
        self.assertEqual(stocked[0]['in_stock'], False)
        self.assertFalse(set(stocked[0]) & self.FIGURES)
        found = client.get('/backlog-work/lookup/variants/', {'q': 'emulsion white'}).json()
        self.assertEqual([row['id'] for row in found], [self.white.id])

    def test_the_whole_list_for_a_picker_that_filters_on_the_page(self):
        """?all=1 lifts the cap: the entry pickers load every record once and
        filter it themselves, as the invoice screens do. Still names only."""
        for n in range(30):
            Customer.objects.create(business=self.business, name=f'Buyer {n:02}', city=self.city)
        client = client_for(self.typist)
        capped = client.get('/backlog-work/lookup/customers/', {'q': ''}).json()
        everyone = client.get('/backlog-work/lookup/customers/', {'q': '', 'all': '1'}).json()
        self.assertEqual(len(capped), 25)
        self.assertEqual(len(everyone), 31)
        for row in everyone:
            self.assertFalse(set(row) & self.FIGURES, row)
        # The SKU travels with a variant, so the page can still search by it.
        [white] = client.get('/backlog-work/lookup/variants/', {'q': '', 'all': '1', 'stock': '1'}).json()
        self.assertEqual((white['keywords'], white['in_stock']), (['BL-1'], True))

    def test_an_entered_invoice_answers_with_the_bill_only(self):
        entry = self.claimed()
        response = client_for(self.typist).post(f'/backlog-work/{entry.id}/sales-invoice/',
                                                self.sale_payload(), format='json')
        self.assertEqual(response.status_code, 201, response.content)
        output = response.json()['output']
        self.assertEqual(output['kind'], 'sales_invoice')
        self.assertEqual(output['detail'], 'Hassan Builders')
        self.assertFalse(set(output) & self.FIGURES)

    def test_the_owner_pages_are_closed_to_data_entry(self):
        client = client_for(self.typist)
        for url in ('/backlog-entries/', '/backlog-batches/', '/backlog-glossary/',
                    '/backlog-entries/metrics/'):
            with self.subTest(url):
                self.assertEqual(client.get(url).status_code, 403)

    def test_a_page_only_takes_records_of_its_type(self):
        entry = self.claimed(type='stock_list')
        response = client_for(self.typist).post(f'/backlog-work/{entry.id}/sales-invoice/',
                                                self.sale_payload(), format='json')
        self.assertEqual(response.status_code, 400)


class EntryAndReviewTests(BacklogFixture):

    def enter_sale(self, user=None):
        entry = self.claimed(user=user)
        client = client_for(user or self.typist)
        output = client.post(f'/backlog-work/{entry.id}/sales-invoice/', self.sale_payload(),
                             format='json').json()['output']
        return entry, output, client

    def test_enter_pay_submit_approve(self):
        entry, output, client = self.enter_sale()
        stock_after_sale = InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand
        self.assertEqual(stock_after_sale, 46)

        paid = client.post(f'/backlog-work/{entry.id}/outputs/{output["id"]}/payments/',
                           {'amount': 5000}, format='json')
        self.assertEqual(paid.status_code, 201, paid.content)

        self.assertEqual(client.post(f'/backlog-work/{entry.id}/submit/', {'seconds_spent': 372},
                                     format='json').status_code, 200)
        entry.refresh_from_db()
        self.assertEqual((entry.status, entry.entered_by, entry.seconds_spent), ('entered', self.typist, 372))

        owner = client_for(self.owner)
        queue = owner.get('/backlog-entries/review-queue/').json()
        self.assertEqual([row['id'] for row in queue], [entry.id])
        image_name = entry.image.name
        self.assertEqual(owner.post(f'/backlog-entries/{entry.id}/approve/').status_code, 200)
        entry.refresh_from_db()
        self.assertEqual(entry.status, 'verified')
        self.assertFalse(entry.image)
        # The photo moves onto the invoice (§9).
        attached = InvoiceImage.objects.get(sales_invoice_id=output['record_id'])
        self.assertEqual(attached.image.name, image_name)
        self.assertEqual(BacklogReview.objects.get(entry=entry).outcome, 'approved')

    def test_a_payment_on_a_page_sent_back(self):
        from accounts.models import MoneyAccount
        cash = MoneyAccount.objects.create(business=self.business, name='Counter', type='cash', is_default=True)
        entry, output, client = self.enter_sale()
        client.post(f'/backlog-work/{entry.id}/submit/')
        client_for(self.owner).post(f'/backlog-entries/{entry.id}/send-back/', {'reason': 'Add the cash'},
                                    format='json')
        again = client_for(self.second)
        self.assertEqual(again.post(f'/backlog-work/{entry.id}/claim/').status_code, 200)
        # Exactly what the payments dialog sends.
        body = {'amount': 3000, 'desc': '', 'account': cash.id, 'payment_method': 'cash',
                'date': timezone.localdate().isoformat()}
        paid = again.post(f'/backlog-work/{entry.id}/outputs/{output["id"]}/payments/', body, format='json')
        self.assertEqual(paid.status_code, 201, paid.content)

    def test_what_the_khaata_settles_without_the_balance(self):
        """BUGS.md #004: the entry person's dialog learns how much of this
        invoice the khaata covers - and so what one more payment may be -
        but never the customer's balance or the credits behind it."""
        import datetime
        from accounts.models import MoneyAccount, PartyPayment, Transaction
        cash = MoneyAccount.objects.create(business=self.business, name='Counter', type='cash', is_default=True)
        # PKR 10,000 the customer paid on account, before this bill.
        money = Transaction.objects.create(
            business=self.business, account=cash, type='payment_received', amount=10000,
            date=datetime.date(2019, 1, 1), status='C', payment_method='cash')
        PartyPayment.objects.create(business=self.business, transaction=money, customer=self.customer)

        entry, output, client = self.enter_sale()     # 4 x 2,150 = 8,600
        url = f'/backlog-work/{entry.id}/outputs/{output["id"]}/'
        settled = client.get(url + 'settlement/')
        self.assertEqual(settled.status_code, 200, settled.content)
        data = settled.json()
        # The invoice can still take its own payment (owner's rule, 27 Nov):
        # the khaata's share would go back on account.
        self.assertEqual((data['total'], data['settled_from_khaata'], data['room'], data['still_owed']),
                         (8600, 8600, 8600, 0))
        # One line for this invoice: no credit's remaining amount, date or reference.
        self.assertEqual(data['settled_by'], [{'kind': 'khaata', 'id': 0,
                                               'label': "Already on the customer's khaata",
                                               'reference': '', 'date': None, 'applied': 8600}])
        self.assertNotIn('overpaid', data)
        self.assertNotIn('1400', settled.content.decode())     # what is left on account

        body = {'amount': 100, 'account': cash.id, 'payment_method': 'cash',
                'date': timezone.localdate().isoformat()}
        self.assertEqual(client.post(url + 'payments/', body, format='json').status_code, 201)

    def test_saving_a_page_keeps_the_bills_date(self):
        """The date is read back as the shop's day, so saving it again - as
        every correction and every approval does - leaves it alone."""
        entry = self.claimed()
        client = client_for(self.typist)
        payload = {**self.sale_payload(), 'date_issued': '2025-05-05', 'date_due': '2025-05-05'}
        output = client.post(f'/backlog-work/{entry.id}/sales-invoice/', payload, format='json').json()['output']
        url = f'/backlog-work/{entry.id}/outputs/{output["id"]}/'
        values = client.get(url).json()['values']
        self.assertEqual(values['date_issued'], '2025-05-05')

        line = values['lines'][0]
        again = {**payload, 'date_issued': values['date_issued'],
                 'items': [{'id': line['id'], 'product_id': self.white.id, 'quantity': 4, 'unit_price': 2150}]}
        for _ in range(2):
            self.assertEqual(client.put(url, again, format='json').status_code, 200)
        self.assertEqual(client.get(url).json()['values']['date_issued'], '2025-05-05')

    def test_submit_needs_something_entered(self):
        entry = self.claimed()
        self.assertEqual(client_for(self.typist).post(f'/backlog-work/{entry.id}/submit/').status_code, 400)

    def test_send_back_keeps_the_records_and_goes_to_the_top(self):
        entry, output, client = self.enter_sale()
        client.post(f'/backlog-work/{entry.id}/submit/')
        owner = client_for(self.owner)
        self.assertEqual(owner.post(f'/backlog-entries/{entry.id}/send-back/', {}).status_code, 400)
        response = owner.post(f'/backlog-entries/{entry.id}/send-back/', {'reason': 'Line 1 is 12, not 4'},
                              format='json')
        self.assertEqual(response.status_code, 200)
        entry.refresh_from_db()
        self.assertEqual((entry.status, entry.rejection_count, entry.review_note),
                         ('pending', 1, 'Line 1 is 12, not 4'))
        self.assertTrue(BacklogOutput.objects.filter(entry=entry).exists())
        self.entry()  # an older page in the pool does not jump ahead of it
        first = client_for(self.second).get('/backlog-work/queue/').json()['items'][0]
        self.assertEqual(first['id'], entry.id)

    def test_accuracy_is_approved_over_reviewed(self):
        for outcome in ('approve', 'send-back', 'approve'):
            entry, _, client = self.enter_sale()
            client.post(f'/backlog-work/{entry.id}/submit/')
            client_for(self.owner).post(f'/backlog-entries/{entry.id}/{outcome}/', {'reason': 'x'},
                                        format='json')
        mine = [row for row in person_metrics(self.business) if row['user']['id'] == self.typist.id][0]
        self.assertEqual((mine['approved'], mine['reviewed'], mine['accuracy']), (2, 3, 66.7))

    def test_only_the_owner_reviews(self):
        entry, _, client = self.enter_sale()
        client.post(f'/backlog-work/{entry.id}/submit/')
        staff = User.objects.create_user(email='staff@example.com', password='pw', role=User.EMPLOYEE)
        employee = Employee.objects.create(user=staff, business=self.business, created_by=self.owner)
        EmployeeAccess.objects.create(employee=employee, permissions={'backlog_entries': {
            'view': True, 'create': True, 'edit': True, 'delete': True}})
        self.assertEqual(client_for(staff).post(f'/backlog-entries/{entry.id}/approve/').status_code, 403)

    def test_the_owner_corrects_an_entered_invoice_in_place(self):
        entry, output, client = self.enter_sale()
        client.post(f'/backlog-work/{entry.id}/outputs/{output["id"]}/payments/', {'amount': 1000},
                    format='json')
        client.post(f'/backlog-work/{entry.id}/submit/')
        owner = client_for(self.owner)

        # The page under review opens on the entry screen, with everything typed.
        self.assertEqual(owner.get(f'/backlog-work/{entry.id}/').status_code, 200)
        values = owner.get(f'/backlog-work/{entry.id}/outputs/{output["id"]}/').json()['values']
        self.assertEqual(values['party'], {'id': self.customer.id, 'label': 'Hassan Builders'})
        self.assertEqual([(l['quantity'], l['price']) for l in values['lines']], [(4, 2150)])
        self.assertEqual([p['amount'] for p in values['payments']], [1000])

        # Corrected through the invoice update: the stock follows.
        line = values['lines'][0]
        payload = {**self.sale_payload(), 'items': [{'id': line['id'], 'product_id': self.white.id,
                                                     'quantity': 12, 'unit_price': 2150}]}
        response = owner.put(f'/backlog-work/{entry.id}/outputs/{output["id"]}/', payload, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand, 38)

        payment = values['payments'][0]['id']
        self.assertEqual(owner.delete(
            f'/backlog-work/{entry.id}/outputs/{output["id"]}/payments/{payment}/').status_code, 204)
        self.assertFalse(SalesInvoice.objects.get(pk=output['record_id']).payment_receipts.exists())

        # A line corrected downwards is replaced: its 12 come back, 2 go out.
        payload = {**self.sale_payload(), 'items': [{'id': None, 'product_id': self.white.id, 'quantity': 2,
                                                     'unit_price': 2150}]}
        response = owner.put(f'/backlog-work/{entry.id}/outputs/{output["id"]}/', payload, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand, 48)

        # Review opens records, not the page itself: submitting stays with entry.
        self.assertEqual(owner.post(f'/backlog-work/{entry.id}/submit/').status_code, 403)
        # And the entry person has handed it in, so it is closed to them.
        self.assertEqual(client.get(f'/backlog-work/{entry.id}/').status_code, 403)


class DeletingOutputsTests(BacklogFixture):

    def test_deleting_a_sales_invoice_returns_its_stock(self):
        entry = self.claimed()
        client = client_for(self.typist)
        output = client.post(f'/backlog-work/{entry.id}/sales-invoice/', self.sale_payload(quantity=7),
                             format='json').json()['output']
        self.assertEqual(InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand, 43)
        self.assertEqual(client.delete(f'/backlog-work/{entry.id}/outputs/{output["id"]}/').status_code, 204)
        self.assertEqual(InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand, 50)
        self.assertFalse(SalesInvoice.objects.filter(pk=output['record_id']).exists())

    def test_deleting_a_purchase_invoice_takes_its_stock_back(self):
        entry = self.claimed(type='purchase_invoice')
        client = client_for(self.typist)
        payload = {'invoice_number': 'P-1', 'supplier': self.supplier.id, 'status': 'R',
                   'date_issued': timezone.now().isoformat(),
                   'items': [{'product_id': self.white.id, 'quantity': 10, 'unit_cost': 1800}]}
        response = client.post(f'/backlog-work/{entry.id}/purchase-invoice/', payload, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        output = response.json()['output']
        self.assertEqual(InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand, 60)
        client.delete(f'/backlog-work/{entry.id}/outputs/{output["id"]}/')
        self.assertEqual(InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand, 50)
        self.assertFalse(PurchaseInvoice.objects.filter(pk=output['record_id']).exists())

    def test_a_purchase_entered_and_corrected_as_the_screen_sends_it(self):
        entry = self.claimed(type='purchase_invoice')
        client = client_for(self.typist)
        day = timezone.localdate().isoformat()
        payload = {'invoice_number': 'P-2', 'supplier': self.supplier.id, 'status': 'R',
                   'date_issued': day, 'date_due': day, 'delivery': None, 'notes': '',
                   'tax': {'value': 0, 'type': 'percentage'}, 'project': None,
                   'items': [{'id': None, 'product_id': self.white.id, 'quantity': 10, 'unit_cost': 1800}]}
        response = client.post(f'/backlog-work/{entry.id}/purchase-invoice/', payload, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        output = response.json()['output']
        values = client.get(f'/backlog-work/{entry.id}/outputs/{output["id"]}/').json()['values']
        self.assertEqual((values['status'], values['party']['id']), ('R', self.supplier.id))

        line = values['lines'][0]
        payload['items'] = [{'id': line['id'], 'product_id': self.white.id, 'quantity': 6, 'unit_cost': 1800}]
        response = client.put(f'/backlog-work/{entry.id}/outputs/{output["id"]}/', payload, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand, 56)

    def test_a_stock_line_carries_price_cost_and_reorder_level(self):
        """Optional on a stock page. A field first set on a correction is
        still put back on delete."""
        entry = self.claimed(type='stock_list')
        client = client_for(self.typist)
        response = client.post(f'/backlog-work/{entry.id}/inventory/', {
            'product': self.white.id, 'quantity': 40, 'unit_price': 2300, 'unit_cost': None}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        output = response.json()['output']
        row = InventoryItem.objects.get(pk=self.stock.pk)
        # An empty field leaves the row's own value.
        self.assertEqual((row.quantity_on_hand, row.unit_price, row.unit_cost, row.reorder_level),
                         (40, 2300, 1800, None))
        self.assertEqual(client.get(f'/backlog-work/{entry.id}/outputs/{output["id"]}/').json()['values']['unit_price'],
                         2300)

        response = client.put(f'/backlog-work/{entry.id}/outputs/{output["id"]}/', {
            'quantity': 40, 'unit_price': 2300, 'unit_cost': 1900, 'reorder_level': 5}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        row.refresh_from_db()
        self.assertEqual((row.unit_cost, row.reorder_level), (1900, 5))
        self.assertEqual(client.put(f'/backlog-work/{entry.id}/outputs/{output["id"]}/', {
            'quantity': 40, 'reorder_level': -1}, format='json').status_code, 400)

        client.delete(f'/backlog-work/{entry.id}/outputs/{output["id"]}/')
        row.refresh_from_db()
        self.assertEqual((row.quantity_on_hand, row.unit_price, row.unit_cost, row.reorder_level),
                         (50, 2150, 1800, None))

    def test_a_stock_line_on_an_existing_row_is_put_back(self):
        InventoryItem.objects.filter(pk=self.stock.pk).update(stock_counted_at=None)
        entry = self.claimed(type='stock_list')
        client = client_for(self.typist)
        response = client.post(f'/backlog-work/{entry.id}/inventory/',
                               {'product': self.white.id, 'quantity': 42, 'counted_at': '2026-10-01'},
                               format='json')
        self.assertEqual(response.status_code, 201, response.content)
        output = response.json()['output']
        self.assertFalse(output['created'])
        row = InventoryItem.objects.get(pk=self.stock.pk)
        self.assertEqual((row.quantity_on_hand, str(local_day(row.stock_counted_at))), (42, '2026-10-01'))
        # The response never shows the stock that was there before.
        self.assertNotIn('50', str(output))
        client.delete(f'/backlog-work/{entry.id}/outputs/{output["id"]}/')
        row.refresh_from_db()
        self.assertEqual((row.quantity_on_hand, local_day(row.stock_counted_at)), (50, None))

    def test_only_invoices_and_stock_lists_are_uploaded(self):
        """Product and price lists are not taken, for now."""
        owner = client_for(self.owner)
        for kind in ('product_list', 'price_list'):
            response = owner.post('/backlog-batches/', {'type': kind, 'files': [upload('p.png', png())]},
                                  format='multipart')
            self.assertEqual(response.status_code, 400, kind)
        self.assertFalse(BacklogEntry.objects.filter(type__in=['product_list', 'price_list']).exists())


class NewRecordsTests(BacklogFixture):
    """BUGS.md #006: a customer or supplier the page names but MarketPro
    lacks is created from the picker. A product only from a stock page,
    without stock: one made to finish an invoice came with made-up stock
    (root/new_records.py, backlog/new_products.py)."""

    def test_a_new_customer_from_a_backlog_page_takes_no_balance(self):
        """An opening balance is a money figure; typed while entering an old
        bill it is a guess, so the backlog never records one."""
        from accounts.models import PartyOpeningBalance
        entry = self.claimed()
        client = client_for(self.typist)
        url = f'/backlog-work/{entry.id}/new-customer/'
        self.assertEqual(client.post(url, {'name': 'Shafiq Ahmed', 'city': 99999}, format='json').status_code, 400)
        response = client.post(url, {
            'name': ' Shafiq Ahmed ', 'phone': '0300 1112223', 'city': self.city.id,
            'opening_balance': {'amount': 5000, 'as_of_date': '2019-01-01'}}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        customer = Customer.objects.get(pk=response.json()['id'])
        self.assertEqual(response.json(), {'id': customer.id, 'label': 'Shafiq Ahmed'})
        self.assertEqual((customer.business, customer.city), (self.business, self.city))
        self.assertFalse(PartyOpeningBalance.objects.filter(person=customer.person).exists())

    def test_a_new_supplier_from_a_backlog_page(self):
        from accounts.models import PartyOpeningBalance
        entry = self.claimed(type='purchase_invoice')
        response = client_for(self.typist).post(f'/backlog-work/{entry.id}/new-supplier/', {
            'name': 'Nippon', 'business_name': 'Nippon Paint Pakistan',
            'opening_balance': {'amount': 3000, 'as_of_date': '2019-01-01'}}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['label'], 'Nippon (Nippon Paint Pakistan)')
        self.assertFalse(PartyOpeningBalance.objects.filter(person__supplier__id=response.json()['id']).exists())

    def test_products_are_not_created_from_an_invoice(self):
        """Only a stock page makes products; the invoice screens' endpoints
        for it are gone."""
        entry = self.claimed()
        body = {'name': 'Enamel', 'unit': self.unit.id}
        typist = client_for(self.typist)
        self.assertEqual(typist.post(f'/backlog-work/{entry.id}/new-product/', body, format='json').status_code, 400)
        self.assertEqual(typist.post(f'/backlog-work/{entry.id}/products/{self.paint.id}/variants/',
                                     {'variants': [{'attributes': {'Shade': 'Ivory'}}]},
                                     format='json').status_code, 400)
        # Gone: a 404, or a 405 where the path now reads as a product's own.
        gone = (404, 405)
        owner = client_for(self.owner)
        self.assertIn(owner.post('/products/create-with-stock/', body, format='json').status_code, gone)
        self.assertIn(owner.get(f'/products/{self.paint.id}/variants-and-stock/').status_code, gone)
        self.assertFalse(Product.objects.filter(name='Enamel').exists())

    def test_a_stock_page_creates_a_product_without_stock(self):
        """The stock line entered next is the count: it makes the row."""
        entry = self.claimed(type='stock_list')
        client = client_for(self.typist)
        url = f'/backlog-work/{entry.id}/new-product/'
        self.assertEqual(client.post(url, {'name': 'Enamel', 'unit': self.unit.id, 'variants': [
            {'attributes': {'Colour': 'Black'}}, {'attributes': {'Colour': 'black'}}]},
            format='json').status_code, 400)
        self.assertEqual(client.post(url, {'name': 'Enamel', 'unit': self.unit.id, 'variants': [
            {'attributes': {'Colour': ' '}}]}, format='json').status_code, 400)
        response = client.post(url, {
            'name': 'Enamel', 'unit': self.unit.id, 'desc': 'Gloss',
            'variants': [{'attributes': {'Colour': 'Black'}}, {'attributes': {'Colour': 'Red'}}],
            'stock': [{'quantity': 99}]}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        product = Product.objects.get(name='Enamel', business=self.business)
        self.assertEqual(response.json(), {
            'product': {'id': product.id, 'label': 'Enamel'},
            'variants': [{'id': v.id, 'label': f'Enamel ({v.name})'} for v in product.variants.order_by('id')]})
        self.assertEqual([v.name for v in product.variants.order_by('id')], ['Black', 'Red'])
        self.assertFalse(InventoryItem.objects.filter(product__base=product).exists())

        black = response.json()['variants'][0]['id']
        line = client.post(f'/backlog-work/{entry.id}/inventory/',
                           {'product': black, 'quantity': 12, 'counted_at': '2026-10-01'}, format='json')
        self.assertEqual(line.status_code, 201, line.content)
        self.assertEqual(InventoryItem.objects.get(product_id=black).quantity_on_hand, 12)

        rows = client_for(self.owner).get(f'/backlog-entries/{entry.id}/').json()['new_records']
        self.assertEqual([(r['kind'], r['record_id'], r['label'], r['detail']) for r in rows],
                         [('product', product.id, 'Enamel', '2 variants · Tin')])

    def test_a_stock_page_adds_variants_to_a_product_it_has(self):
        entry = self.claimed(type='stock_list')
        client = client_for(self.typist)
        url = f'/backlog-work/{entry.id}/products/{self.paint.id}/variants/'
        shown = client.get(url).json()
        self.assertEqual((shown['name'], shown['unit'], [v['label'] for v in shown['variants']]),
                         ('Weather Emulsion', {'id': self.unit.id, 'label': 'Tin'},
                          ['Weather Emulsion (Sweet White)']))
        self.assertNotIn('2150', str(shown))

        self.assertEqual(client.post(url, {'variants': []}, format='json').status_code, 400)
        self.assertEqual(client.post(url, {'variants': [{'attributes': {'Shade': 'sweet white'}}]},
                                     format='json').status_code, 400)
        response = client.post(url, {'name': 'Renamed', 'variants': [{'attributes': {'Shade': 'Ivory'}}]},
                               format='json')
        self.assertEqual(response.status_code, 201, response.content)
        ivory = ProductVariant.objects.get(base=self.paint, name='Ivory')
        self.assertEqual(response.json()['variants'], [{'id': ivory.id, 'label': 'Weather Emulsion (Ivory)'}])
        # Only variants are added: the product's details stay as they were.
        self.paint.refresh_from_db()
        self.assertEqual(self.paint.name, 'Weather Emulsion')
        self.assertFalse(InventoryItem.objects.filter(product=ivory).exists())

        rows = client_for(self.owner).get(f'/backlog-entries/{entry.id}/').json()['new_records']
        self.assertEqual([(r['kind'], r['record_id'], r['label'], r['detail']) for r in rows],
                         [('variant', self.paint.id, 'Weather Emulsion (Ivory)', 'new variant')])
        # The note tying the variant to this page is in the audit trail, under
        # the person who added it.
        from audit.models import AuditEvent
        note = BacklogNewRecord.objects.get(entry=entry, variant=ivory)
        event = AuditEvent.objects.get(model='backlog.backlognewrecord', object_id=str(note.id))
        self.assertEqual((event.action, event.actor, event.business_id),
                         ('bulk_create', self.typist, self.business.id))
        elsewhere = Business.objects.create(name='Elsewhere', owner=self.owner, phone='03000000000')
        theirs = Product.objects.create(business=elsewhere, name='Theirs', unit=self.unit)
        self.assertEqual(client.get(f'/backlog-work/{entry.id}/products/{theirs.id}/variants/').status_code, 404)

    def test_the_owner_sees_what_was_added_from_the_page(self):
        entry = self.claimed()
        client = client_for(self.typist)
        customer = client.post(f'/backlog-work/{entry.id}/new-customer/', {
            'name': 'Shafiq Ahmed', 'city': self.city.id}, format='json').json()

        rows = client_for(self.owner).get(f'/backlog-entries/{entry.id}/').json()['new_records']
        self.assertEqual([(r['kind'], r['record_id'], r['label'], r['detail'], r['opening_balance']) for r in rows],
                         [('customer', customer['id'], 'Shafiq Ahmed', 'Sukkur', None)])
        # The entry person's view of the page carries none of it.
        self.assertNotIn('new_records', client.get(f'/backlog-work/{entry.id}/').json())

    def test_the_invoice_screens_create_with_a_balance(self):
        """The invoice screens' endpoints make the same records, without a
        page, and do take the opening balance - closed to a data entry
        account."""
        from accounts.models import PartyOpeningBalance
        owner = client_for(self.owner)
        customer = owner.post('/customers/create-with-balance/', {
            'name': 'Walk-in Builders', 'city': self.city.id,
            'opening_balance': {'amount': 750, 'as_of_date': '2026-01-01'}}, format='json')
        self.assertEqual(customer.status_code, 201, customer.content)
        self.assertEqual(PartyOpeningBalance.objects.get(person__customer__id=customer.json()['id']).amount, 750)

        supplier = owner.post('/suppliers/create-with-balance/', {'name': 'Nippon'}, format='json')
        self.assertEqual((supplier.status_code, supplier.json()['label']), (201, 'Nippon'))
        self.assertFalse(BacklogNewRecord.objects.exists())

        typist = client_for(self.typist)
        for url in ('/customers/create-with-balance/', '/suppliers/create-with-balance/'):
            self.assertEqual(typist.post(url, {'name': 'X'}, format='json').status_code, 403, url)

    def test_staff_can_read_the_names_lookup(self):
        staff = User.objects.create_user(email='staff-lookup@example.com', password='pw', role=User.EMPLOYEE)
        Employee.objects.create(user=staff, business=self.business, created_by=self.owner)
        response = client_for(staff).get('/backlog-work/lookup/units/')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('Tin', [row['label'] for row in response.json()])
        # The rest of the entry screens stays closed to them.
        self.assertEqual(client_for(staff).get('/backlog-work/queue/').status_code, 403)

    def test_only_with_a_page_open(self):
        entry = self.entry()
        response = client_for(self.typist).post(f'/backlog-work/{entry.id}/new-customer/', {
            'name': 'X', 'city': self.city.id}, format='json')
        self.assertEqual(response.status_code, 403)


class GlossaryTests(BacklogFixture):

    def test_versions_are_exact(self):
        owner = client_for(self.owner)
        first = owner.post('/backlog-glossary/', {'term': 'S.W', 'meaning': 'Sweet White', 'kind': 'shade'},
                           format='json').json()
        owner.post('/backlog-glossary/', {'term': 'Gln', 'meaning': 'Gallon', 'kind': 'unit'}, format='json')
        owner.patch(f'/backlog-glossary/{first["id"]}/', {'meaning': 'Sweet White (shade)'}, format='json')
        listing = owner.get('/backlog-glossary/').json()
        self.assertEqual(listing['version'], 3)
        self.assertEqual(sorted(e['meaning'] for e in listing['entries']), ['Gallon', 'Sweet White (shade)'])
        at = lambda v: sorted(GlossaryEntry.objects.filter(business=self.business).at_version(v)
                              .values_list('meaning', flat=True))
        self.assertEqual(at(1), ['Sweet White'])
        self.assertEqual(at(2), ['Gallon', 'Sweet White'])
        self.assertEqual(at(3), ['Gallon', 'Sweet White (shade)'])
        gln = [e for e in listing['entries'] if e['term'] == 'Gln'][0]
        owner.delete(f'/backlog-glossary/{gln["id"]}/')
        self.assertEqual(at(4), ['Sweet White (shade)'])
        self.assertEqual(at(3), ['Gallon', 'Sweet White (shade)'])

    def test_a_suggestion_becomes_a_term_with_its_page(self):
        entry = self.claimed()
        typist = client_for(self.typist)
        self.assertEqual(typist.get('/backlog-work/glossary/').status_code, 200)
        response = typist.post('/backlog-work/glossary-suggestions/', {
            'term': 'Bhai jan', 'meaning': 'Hassan Builders', 'kind': 'customer',
            'customer': self.customer.id, 'entry': entry.id}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        owner = client_for(self.owner)
        pending = owner.get('/backlog-glossary-suggestions/').json()
        self.assertEqual(pending[0]['links_to']['name'], 'Hassan Builders')
        owner.post(f'/backlog-glossary-suggestions/{pending[0]["id"]}/approve/')
        row = GlossaryEntry.objects.get(term='Bhai jan')
        self.assertEqual((row.source_entry, row.valid_from, row.customer), (entry, 1, self.customer))
        self.assertEqual(GlossarySuggestion.objects.get().status, 'approved')

    def test_submit_records_the_glossary_version(self):
        client_for(self.owner).post('/backlog-glossary/', {'term': 'a', 'meaning': 'b'}, format='json')
        entry = self.claimed()
        client = client_for(self.typist)
        client.post(f'/backlog-work/{entry.id}/sales-invoice/', self.sale_payload(), format='json')
        client.post(f'/backlog-work/{entry.id}/submit/')
        entry.refresh_from_db()
        self.assertEqual(entry.glossary_version, 1)


class StockCountTests(BacklogFixture):
    """§8: lines dated on or before a product's stock count move nothing."""

    def setUp(self):
        self.today = timezone.localdate()
        self.counted = self.today - timedelta(days=10)
        # A count typed in for that day: 15:00 then (root/moments.py).
        InventoryItem.objects.filter(pk=self.stock.pk).update(stock_counted_at=new_moment(self.counted))

    def sale(self, day, quantity=3):
        client = client_for(self.owner)
        when = timezone.make_aware(timezone.datetime(day.year, day.month, day.day, 12, 0))
        response = client.post('/sales-invoices/create-with-items/', {
            'customer': self.customer.id, 'date_issued': when.isoformat(), 'invoice_number': f'S-{day}',
            'items': [{'product_id': self.white.id, 'quantity': quantity, 'unit_price': 100}]}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return SalesInvoice.objects.get(pk=response.json()['id'])

    def on_hand(self):
        return InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand

    def test_a_sale_before_the_count_moves_nothing(self):
        invoice = self.sale(self.counted - timedelta(days=30))
        self.assertEqual(self.on_hand(), 50)
        line = invoice.invoice_items.get()
        self.assertTrue(line.stock_skipped and line.is_deducted)
        self.assertFalse(line.restocks.exists())

    def test_a_sale_after_the_count_moves_stock(self):
        self.sale(self.today)
        self.assertEqual(self.on_hand(), 47)

    def test_moving_the_date_across_the_count_moves_exactly_the_ledger(self):
        invoice = self.sale(self.today)
        self.assertEqual(self.on_hand(), 47)
        client = client_for(self.owner)
        before = timezone.make_aware(timezone.datetime(2020, 1, 5, 12, 0))
        client.patch(f'/sales-invoices/{invoice.id}/', {'date_issued': before.isoformat()}, format='json')
        self.assertEqual(self.on_hand(), 50)
        self.assertTrue(invoice.invoice_items.get().stock_skipped)
        client.patch(f'/sales-invoices/{invoice.id}/', {'date_issued': timezone.now().isoformat()},
                     format='json')
        self.assertEqual(self.on_hand(), 47)
        self.assertFalse(invoice.invoice_items.get().stock_skipped)

    def test_a_purchase_follows_its_delivery_date(self):
        client = client_for(self.owner)
        old = (self.counted - timedelta(days=1)).isoformat()
        response = client.post('/purchase-invoices/create-with-items/', {
            'supplier': self.supplier.id, 'status': 'R', 'date_issued': timezone.now().isoformat(),
            'delivery': old, 'invoice_number': 'P-old',
            'items': [{'product_id': self.white.id, 'quantity': 5, 'unit_cost': 10}]}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.on_hand(), 50)
        invoice = PurchaseInvoice.objects.get(pk=response.json()['id'])
        client.patch(f'/purchase-invoices/{invoice.id}/', {'delivery': self.today.isoformat()}, format='json')
        self.assertEqual(self.on_hand(), 55)

    def test_a_recount_is_not_reprocessed(self):
        invoice = self.sale(self.today)
        self.assertEqual(self.on_hand(), 47)
        # Counted again today, at 45: the sale is in that count, and editing
        # the invoice afterwards (its date unchanged) moves nothing.
        owner = client_for(self.owner)
        owner.patch(f'/inventory/{self.business.inventory_glance.id}/items/{self.stock.id}/',
                    {'quantity': 45, 'quantity_on_hand': 45}, format='json')
        row = InventoryItem.objects.get(pk=self.stock.pk)
        self.assertEqual((row.quantity_on_hand, local_day(row.stock_counted_at)), (45, self.today))
        line = invoice.invoice_items.get()
        response = owner.post(f'/sales-invoices/{invoice.id}/update-with-items/', {
            'customer': self.customer.id, 'notes': 'edited', 'invoice_number': invoice.invoice_number,
            'date_issued': invoice.date_issued.isoformat(),
            'items': [{'id': line.id, 'product_id': self.white.id, 'quantity': 3, 'unit_price': 100}]},
            format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.on_hand(), 45)
        self.assertFalse(invoice.invoice_items.get().stock_skipped)

    def test_a_price_edit_is_not_a_count(self):
        client_for(self.owner).patch(
            f'/inventory/{self.business.inventory_glance.id}/items/{self.stock.id}/',
            {'unit_price': 9999}, format='json')
        self.assertEqual(local_day(InventoryItem.objects.get(pk=self.stock.pk).stock_counted_at), self.counted)

    def test_a_return_before_the_count_adds_nothing(self):
        invoice = self.sale(self.today)
        line = invoice.invoice_items.get()
        returned = ReturnedItem.objects.create(business=self.business, invoice_item=line, quantity=1)
        ReturnedItem.objects.filter(pk=returned.pk).update(
            created_at=timezone.make_aware(timezone.datetime(2020, 1, 1, 12, 0)))
        client_for(self.owner).post(f'/returned-items/{returned.id}/inventory-return/')
        self.assertEqual(self.on_hand(), 47)


class JoinedPagesTests(BacklogFixture):
    """An invoice that runs across several pages (BUGS #003): later pages of
    the same upload are joined to the first, leave the queue, and go
    wherever it goes."""

    def batch(self, type='sales_invoice'):
        return UploadBatch.objects.create(business=self.business, uploaded_by=self.owner, type=type)

    def pages(self, batch, count, type='sales_invoice'):
        return [self.entry(type=type, batch=batch) for _ in range(count)]

    def claim(self, entry, user=None):
        response = client_for(user or self.typist).post(f'/backlog-work/{entry.id}/claim/')
        self.assertEqual(response.status_code, 200, response.content)

    def join(self, entry, page_id=None, user=None):
        body = {'page_id': page_id} if page_id else {}
        return client_for(user or self.typist).post(f'/backlog-work/{entry.id}/pages/', body, format='json')

    def test_add_the_next_page_and_detach(self):
        batch = self.batch()
        first, second, third = self.pages(batch, 3)
        purchase = self.entry(type='purchase_invoice', batch=batch)   # same upload, other type
        self.claim(first)

        joined = self.join(first)
        self.assertEqual(joined.status_code, 201, joined.content)
        self.assertEqual([(p['id'], p['page_number']) for p in joined.json()['pages']],
                         [(first.id, 1), (second.id, 2)])
        self.assertTrue(joined.json()['can_add_page'])
        body = self.join(first).json()
        self.assertEqual([p['id'] for p in body['pages']], [first.id, second.id, third.id])
        # The purchase invoice in the same upload is not a page of this one.
        self.assertFalse(body['can_add_page'])
        self.assertEqual(self.join(first).status_code, 400)

        second.refresh_from_db()
        self.assertEqual((second.status, second.part_of_id, second.joined_by), ('joined', first.id, self.typist))
        # Out of the queue, and no one can take it on its own.
        queued = [row['id'] for row in client_for(self.second).get('/backlog-work/queue/').json()['items']]
        self.assertNotIn(second.id, queued)
        self.assertIn(purchase.id, queued)
        self.assertEqual(client_for(self.second).post(f'/backlog-work/{second.id}/claim/').status_code, 409)

        # Detach page 2: back in the queue, and page 3 becomes page 2.
        detached = client_for(self.typist).delete(f'/backlog-work/{first.id}/pages/{second.id}/')
        self.assertEqual(detached.status_code, 200, detached.content)
        self.assertEqual([(p['id'], p['page_number']) for p in detached.json()['pages']],
                         [(first.id, 1), (third.id, 2)])
        second.refresh_from_db()
        self.assertEqual((second.status, second.part_of_id, second.page_number), ('pending', None, 1))

    def test_which_pages_can_be_chosen(self):
        batch = self.batch()
        first, second, third = self.pages(batch, 3)
        other_upload = self.entry(batch=self.batch())
        someone_elses = self.entry(batch=batch)
        self.claim(someone_elses, user=self.second)
        self.claim(first)

        listed = client_for(self.typist).get(f'/backlog-work/{first.id}/pages/').json()
        self.assertEqual([row['id'] for row in listed], [second.id, third.id])
        self.assertEqual(self.join(first, page_id=third.id).status_code, 201)
        for page in (other_upload, someone_elses, first):
            with self.subTest(page=page.id):
                self.assertEqual(self.join(first, page_id=page.id).status_code, 400)

        # Only on the person's own open page.
        self.assertEqual(self.join(first, page_id=second.id, user=self.second).status_code, 403)

    def test_a_page_that_starts_its_own_invoice_is_not_joined(self):
        batch = self.batch()
        first, second, third = self.pages(batch, 3)
        self.claim(second)
        self.join(second)                       # second + third
        client_for(self.typist).post(f'/backlog-work/{second.id}/release/')
        self.claim(first)
        self.assertEqual(self.join(first, page_id=second.id).status_code, 400)
        self.assertEqual(self.join(first).status_code, 400)

    def test_never_on_a_stock_list(self):
        batch = self.batch(type='stock_list')
        first, _ = self.pages(batch, 2, type='stock_list')
        self.claim(first)
        self.assertEqual(self.join(first).status_code, 400)

    def test_release_and_return_keep_the_pages_together(self):
        batch = self.batch()
        first, second = self.pages(batch, 2)
        self.claim(first)
        self.join(first)
        client_for(self.typist).post(f'/backlog-work/{first.id}/release/')
        self.claim(first, user=self.second)
        pages = client_for(self.second).get(f'/backlog-work/{first.id}/').json()['pages']
        self.assertEqual([p['id'] for p in pages], [first.id, second.id])

        client_for(self.second).post(f'/backlog-work/{first.id}/cant-read/', {'note': 'Page 2 is blurred'},
                                     format='json')
        second.refresh_from_db()
        self.assertEqual((second.status, second.part_of_id), ('joined', first.id))

    def test_approval_puts_every_page_on_the_invoice(self):
        batch = self.batch()
        first, second = self.pages(batch, 2)
        self.claim(first)
        self.join(first)
        client = client_for(self.typist)
        output = client.post(f'/backlog-work/{first.id}/sales-invoice/', self.sale_payload(),
                             format='json').json()['output']
        self.assertEqual(client.post(f'/backlog-work/{first.id}/submit/').status_code, 200)

        owner = client_for(self.owner)
        listed = owner.get('/backlog-entries/').json()
        rows = listed['results'] if isinstance(listed, dict) else listed
        self.assertNotIn(second.id, [row['id'] for row in rows])

        names = [first.image.name, second.image.name]
        self.assertEqual(owner.post(f'/backlog-entries/{first.id}/approve/').status_code, 200)
        images = InvoiceImage.objects.filter(sales_invoice_id=output['record_id']).order_by('id')
        self.assertEqual([image.image.name for image in images], names)
        self.assertEqual([image.caption for image in images],
                         [f'Backlog page #{first.id} · page 1 of 2', f'Backlog page #{first.id} · page 2 of 2'])
        second.refresh_from_db()
        self.assertEqual((second.status, bool(second.image)), ('joined', False))


class LineExtrasThroughBacklogTests(BacklogFixture):
    """A backlog page saves its lines through the invoice serializers, so the
    colour code and a line discount work there with no code of its own
    (plans/product-extra-fields.md)."""

    def test_colour_code_and_discount_on_a_backlog_sale(self):
        from root.models import ProductField, ProductFieldLink
        colour = ProductField.objects.create(business=self.business, label='Colour code')
        ProductFieldLink.objects.create(product=self.paint, field=colour, required=True)
        entry = self.claimed()
        client = client_for(self.typist)

        missing = client.post(f'/backlog-work/{entry.id}/sales-invoice/', self.sale_payload(), format='json')
        self.assertEqual(missing.status_code, 400, missing.content)

        payload = self.sale_payload(quantity=2, price=1000)
        payload['items'] = [
            {'product_id': self.white.id, 'quantity': 1, 'unit_price': 1000,
             'extra_fields': {str(colour.id): '1453'}},
            {'product_id': self.white.id, 'quantity': 1, 'unit_price': 1000,
             'extra_fields': {str(colour.id): '5674'}, 'discount': {'type': 'amount', 'value': 100}},
        ]
        response = client.post(f'/backlog-work/{entry.id}/sales-invoice/', payload, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        invoice = SalesInvoice.objects.get(business=self.business)
        self.assertEqual(sorted(line.extra_fields[str(colour.id)] for line in invoice.invoice_items.all()),
                         ['1453', '5674'])
        self.assertEqual(invoice.total, 1900)

        # The entry form reloads them as entered.
        output_id = response.json()['output']['id']
        values = client.get(f'/backlog-work/{entry.id}/outputs/{output_id}/').json()
        lines = sorted(values['values']['lines'], key=lambda line: line['extra_fields_display'][0]['value'])
        self.assertEqual([(line['extra_fields_display'][0]['value'], line['discount']) for line in lines],
                         [('1453', {'type': 'percentage', 'value': 0}), ('5674', {'type': 'amount', 'value': 100})])


class CustomerLookupPhoneTests(BacklogFixture):
    """A customer reads "Name · phone" in the entry pickers (plans part 03, 3.1)."""

    def test_label_has_the_phone_and_name_does_not(self):
        Person.objects.filter(pk=self.customer.person_id).update(phone='03313689402')
        Customer.objects.create(business=self.business, name='No Phone Traders', city=self.city)
        rows = client_for(self.typist).get('/backlog-work/lookup/customers/', {'q': ''}).json()
        by_name = {row['name']: row['label'] for row in rows}
        self.assertEqual(by_name['Hassan Builders'], 'Hassan Builders · 03313689402')
        self.assertEqual(by_name['No Phone Traders'], 'No Phone Traders')


class CountDateTests(BacklogFixture):
    """
    The inventory edit screen's count date: today or earlier, only with a new
    quantity, and optionally carrying forward what has moved since that day.
    """

    def setUp(self):
        self.today = timezone.localdate()
        self.yesterday = self.today - timedelta(days=1)
        self.owner_client = client_for(self.owner)
        self.url = f'/inventory/{self.business.inventory_glance.id}/items/{self.stock.id}/'
        # These start from a row never counted.
        InventoryItem.objects.filter(pk=self.stock.pk).update(stock_counted_at=None)

    def sale(self, day, quantity):
        when = timezone.make_aware(timezone.datetime(day.year, day.month, day.day, 12, 0))
        response = self.owner_client.post('/sales-invoices/create-with-items/', {
            'customer': self.customer.id, 'date_issued': when.isoformat(),
            'invoice_number': f'S-{day}-{quantity}',
            'items': [{'product_id': self.white.id, 'quantity': quantity, 'unit_price': 100}]},
            format='json')
        self.assertEqual(response.status_code, 201, response.content)

    def purchase(self, day, quantity):
        response = self.owner_client.post('/purchase-invoices/create-with-items/', {
            'supplier': self.supplier.id, 'status': 'R', 'date_issued': timezone.now().isoformat(),
            'delivery': day.isoformat(), 'invoice_number': f'P-{day}-{quantity}',
            'items': [{'product_id': self.white.id, 'quantity': quantity, 'unit_cost': 10}]},
            format='json')
        self.assertEqual(response.status_code, 201, response.content)

    def count(self, quantity, day=None):
        body = {'quantity': quantity, 'quantity_on_hand': quantity}
        if day is not None:
            body['stock_counted_at'] = day.isoformat()
        return self.owner_client.patch(self.url, body, format='json')

    def row(self):
        row = InventoryItem.objects.get(pk=self.stock.pk)
        return row.quantity_on_hand, row.quantity, local_day(row.stock_counted_at)

    # -- the two safeguards -------------------------------------------------

    def test_a_count_cannot_be_dated_in_the_future(self):
        response = self.count(60, self.today + timedelta(days=1))
        self.assertEqual(response.status_code, 400)
        self.assertIn('stock_counted_at', response.json())
        self.assertEqual(self.row(), (50, 50, None))

    def test_a_new_date_alone_is_a_count(self):
        # Any figure, any date (plans/stock-count-fixes.md 4.3).
        response = self.owner_client.patch(
            self.url, {'stock_counted_at': self.yesterday.isoformat()}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.row(), (50, 50, self.yesterday))
        # The same figure and date again is no new count.
        self.assertEqual(self.count(50, self.yesterday).status_code, 200)
        self.assertEqual(
            InventoryCostEntry.objects.filter(inventory_item=self.stock, entry_type='count').count(), 1)

    def test_a_count_on_create_needs_a_quantity_and_no_future_date(self):
        other = ProductVariant.objects.create(base=self.paint, name='Off White', sku='BL-2')
        url = f'/inventory/{self.business.inventory_glance.id}/items/'
        tomorrow = (self.today + timedelta(days=1)).isoformat()
        response = self.owner_client.post(url, {
            'product': other.id, 'quantity': 5, 'quantity_on_hand': 5,
            'stock_counted_at': tomorrow}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('stock_counted_at', response.json())

    def test_a_backlog_count_cannot_be_dated_in_the_future(self):
        entry = self.claimed(type='stock_list')
        response = client_for(self.typist).post(f'/backlog-work/{entry.id}/inventory/', {
            'product': self.white.id, 'quantity': 42,
            'counted_at': (self.today + timedelta(days=1)).isoformat()}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.row(), (50, 50, None))

    # -- a count typed in after the day it was taken ------------------------

    def test_a_count_older_than_the_latest_changes_nothing_but_the_history(self):
        self.count(80, self.yesterday)
        response = self.count(60, self.yesterday - timedelta(days=1))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.row(), (80, 80, self.yesterday))

    def test_a_backdated_count_takes_off_what_was_sold_since(self):
        self.sale(self.today, 5)
        self.assertEqual(self.row()[0], 45)
        response = self.count(80, self.yesterday)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.row(), (75, 75, self.yesterday))

    def test_a_backdated_count_adds_what_was_received_since(self):
        self.purchase(self.today, 7)
        self.sale(self.today, 2)
        self.count(80, self.yesterday)
        self.assertEqual(self.row()[0], 85)

    def test_a_line_dated_on_the_count_day_comes_after_it(self):
        # A back-dated count is 9:00, the day's lines 15:00 (24 Dec 2026).
        self.sale(self.yesterday, 4)
        self.sale(self.today, 3)
        self.count(80, self.yesterday)
        self.assertEqual(self.row()[0], 73)

    def test_a_count_dated_today_takes_in_nothing(self):
        self.sale(self.today, 5)
        self.count(80, self.today)
        self.assertEqual(self.row(), (80, 80, self.today))

    def test_after_a_backdated_count_later_lines_move_stock_once(self):
        self.count(80, self.yesterday)
        self.sale(self.today, 6)
        self.assertEqual(self.row()[0], 74)

    def test_the_preview_shows_what_moved_since_the_date(self):
        self.sale(self.today, 5)
        self.purchase(self.today, 2)
        response = self.owner_client.get(
            f'{self.url}movements-after/', {'date': self.yesterday.isoformat()})
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body['sold'], body['received'], body['returned'], body['net']),
                         (5, 2, 0, -3))

        future = (self.today + timedelta(days=1)).isoformat()
        self.assertEqual(self.owner_client.get(
            f'{self.url}movements-after/', {'date': future}).status_code, 400)
        self.assertEqual(self.owner_client.get(
            f'{self.url}movements-after/', {'date': 'not-a-date'}).status_code, 400)

    def test_a_count_on_create_keeps_the_date_it_was_taken(self):
        other = ProductVariant.objects.create(base=self.paint, name='Off White', sku='BL-3')
        url = f'/inventory/{self.business.inventory_glance.id}/items/'
        response = self.owner_client.post(url, {
            'product': other.id, 'quantity': 5, 'quantity_on_hand': 5,
            'stock_counted_at': self.yesterday.isoformat()}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(local_day(InventoryItem.objects.get(product=other).stock_counted_at), self.yesterday)


class DerivedStockFieldsTests(BacklogFixture):
    """
    Only the quantity is typed. On hand = quantity - reserved, reserved is
    never taken from the client (inventory.serializers.DERIVED_STOCK_FIELDS).
    """

    def setUp(self):
        self.owner_client = client_for(self.owner)
        self.items_url = f'/inventory/{self.business.inventory_glance.id}/items/'
        self.url = f'{self.items_url}{self.stock.id}/'
        # These start from a row never counted.
        InventoryItem.objects.filter(pk=self.stock.pk).update(stock_counted_at=None)

    def row(self, pk=None):
        row = InventoryItem.objects.get(pk=pk or self.stock.pk)
        return row.quantity, row.quantity_on_hand, row.quantity_reserved

    def new_variant(self, sku):
        return ProductVariant.objects.create(base=self.paint, name=f'Shade {sku}', sku=sku)

    def test_create_with_only_a_quantity_sets_on_hand(self):
        variant = self.new_variant('DS-1')
        response = self.owner_client.post(self.items_url, {
            'product': variant.id, 'quantity': 12}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        row = InventoryItem.objects.get(product=variant)
        self.assertEqual(self.row(row.pk), (12, 12, 0))
        self.assertEqual(local_day(row.stock_counted_at), timezone.localdate())

    def test_create_ignores_on_hand_and_reserved_from_the_client(self):
        variant = self.new_variant('DS-2')
        response = self.owner_client.post(self.items_url, {
            'product': variant.id, 'quantity': 12, 'quantity_on_hand': 99,
            'quantity_reserved': 5}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        row = InventoryItem.objects.get(product=variant)
        self.assertEqual(self.row(row.pk), (12, 12, 0))
        body = response.json()
        self.assertEqual((body['quantity_on_hand'], body['quantity_reserved']), (12, 0))

    def test_editing_the_quantity_moves_on_hand_with_it(self):
        response = self.owner_client.patch(self.url, {
            'quantity': 60, 'quantity_on_hand': 1, 'quantity_reserved': 9}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.row(), (60, 60, 0))

    def test_on_hand_alone_is_not_a_count(self):
        response = self.owner_client.patch(self.url, {'quantity_on_hand': 10}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        row = InventoryItem.objects.get(pk=self.stock.pk)
        self.assertEqual(self.row(), (50, 50, 0))
        self.assertIsNone(row.stock_counted_at)

    def test_a_price_edit_leaves_on_hand_as_it_was(self):
        InventoryItem.objects.filter(pk=self.stock.pk).update(quantity_on_hand=40)
        self.owner_client.patch(self.url, {'quantity': 50, 'unit_price': 999}, format='json')
        self.assertEqual(self.row(), (50, 40, 0))

    def test_reserved_stock_is_held_back_from_on_hand(self):
        InventoryItem.objects.filter(pk=self.stock.pk).update(quantity_reserved=2)
        self.owner_client.patch(self.url, {'quantity': 30}, format='json')
        self.assertEqual(self.row(), (30, 28, 2))

    def test_the_backlog_count_follows_the_same_rule(self):
        InventoryItem.objects.filter(pk=self.stock.pk).update(quantity_reserved=3)
        entry = self.claimed(type='stock_list')
        response = client_for(self.typist).post(f'/backlog-work/{entry.id}/inventory/', {
            'product': self.white.id, 'quantity': 20}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.row(), (20, 17, 3))

    def test_sales_and_purchases_keep_on_hand_equal_to_quantity(self):
        # The fixture row (50) has never been counted, so today's lines move it.
        when = timezone.now().isoformat()
        response = self.owner_client.post('/sales-invoices/create-with-items/', {
            'customer': self.customer.id, 'date_issued': when, 'invoice_number': 'DS-S1',
            'items': [{'product_id': self.white.id, 'quantity': 4, 'unit_price': 100}]},
            format='json')
        self.assertEqual(response.status_code, 201, response.content)
        response = self.owner_client.post('/purchase-invoices/create-with-items/', {
            'supplier': self.supplier.id, 'status': 'R', 'date_issued': when,
            'invoice_number': 'DS-P1',
            'items': [{'product_id': self.white.id, 'quantity': 10, 'unit_cost': 10}]},
            format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.row(), (56, 56, 0))

        sale = SalesInvoice.objects.get(invoice_number='DS-S1')
        response = self.owner_client.post(f'/sales-invoices/{sale.id}/cancel/')
        self.assertIn(response.status_code, (200, 204), response.content)
        self.assertEqual(self.row(), (60, 60, 0))


class StockRowRequiredTests(BacklogFixture):
    """
    Phase D (plans/stock-count-fixes.md 7, problem 8, Q7): a backlog bill
    takes only items with a stock row and a count date. The shop adds or
    counts an item on request, never from the backlog.
    """

    def setUp(self):
        self.client = client_for(self.typist)
        self.primer = ProductVariant.objects.create(base=self.paint, name='Primer X', sku='BL-PX')

    def sale(self, variant, day=None):
        entry = self.claimed()
        payload = {**self.sale_payload(),
                   'items': [{'product_id': variant.id, 'quantity': 3, 'unit_price': 900}]}
        if day:
            payload['date_issued'] = day.isoformat()
        return entry, payload, self.client.post(f'/backlog-work/{entry.id}/sales-invoice/', payload,
                                                format='json')

    def purchase(self, variant):
        # The second entry person: the typist may have a sales page open.
        entry = self.claimed(user=self.second, type='purchase_invoice')
        payload = {'invoice_number': 'P-PX', 'supplier': self.supplier.id, 'status': 'R',
                   'date_issued': timezone.now().isoformat(),
                   'items': [{'product_id': variant.id, 'quantity': 10, 'unit_cost': 500}]}
        return client_for(self.second).post(f'/backlog-work/{entry.id}/purchase-invoice/', payload,
                                            format='json')

    def add_to_stock(self, variant, day):
        """What the shop does on Create Inventory Item: the item at 0, counted."""
        response = client_for(self.owner).post(f'/inventory/{self.business.inventory_glance.id}/items/', {
            'product': variant.id, 'quantity': 0, 'unit_cost': 500, 'unit_price': 900,
            'stock_counted_at': day.isoformat()}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return InventoryItem.objects.get(product=variant)

    def test_a_sale_of_an_item_not_in_stock_is_refused(self):
        _, _, response = self.sale(self.primer)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()['items'],
                         ["Weather Emulsion (Primer X) isn't in stock. "
                          "Ask someone with Inventory access to add it."])
        self.assertFalse(SalesInvoice.objects.filter(invoice_items__product=self.primer).exists())
        self.assertFalse(InventoryItem.objects.filter(product=self.primer).exists())

    def test_a_purchase_of_an_item_not_in_stock_is_refused(self):
        response = self.purchase(self.primer)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("isn't in stock", response.json()['items'][0])
        self.assertFalse(InventoryItem.objects.filter(product=self.primer).exists())

    def test_an_item_with_no_count_date_is_refused(self):
        InventoryItem.objects.filter(pk=self.stock.pk).update(stock_counted_at=None)
        _, _, response = self.sale(self.white)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()['items'],
                         ['Weather Emulsion (Sweet White) has no count date. '
                          'Ask someone with Inventory access to count it.'])
        response = self.purchase(self.white)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(InventoryItem.objects.get(pk=self.stock.pk).quantity_on_hand, 50)

    def test_saving_a_bill_again_is_refused_once_its_item_has_no_count_date(self):
        entry, payload, response = self.sale(self.white)
        self.assertEqual(response.status_code, 201, response.content)
        output = response.json()['output']
        InventoryItem.objects.filter(pk=self.stock.pk).update(stock_counted_at=None)
        response = self.client.put(f'/backlog-work/{entry.id}/outputs/{output["id"]}/', payload,
                                   format='json')
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn('has no count date', response.json()['items'][0])

    def test_once_added_an_old_bill_is_held_back_and_an_edit_moves_nothing(self):
        """The 22 Dec example: Primer X added at 0 and counted today; a bill
        from 1 Dec with 3 tins moves nothing, then or when saved again."""
        today = timezone.localdate()
        row = self.add_to_stock(self.primer, today)
        entry, payload, response = self.sale(self.primer, day=today - timedelta(days=21))
        self.assertEqual(response.status_code, 201, response.content)
        row.refresh_from_db()
        self.assertEqual(row.quantity_on_hand, 0)
        output = response.json()['output']
        payload['notes'] = 'Phone number fixed'
        response = self.client.put(f'/backlog-work/{entry.id}/outputs/{output["id"]}/', payload,
                                   format='json')
        self.assertEqual(response.status_code, 200, response.content)
        row.refresh_from_db()
        self.assertEqual(row.quantity_on_hand, 0)

    def test_the_invoice_picker_marks_what_cannot_be_picked(self):
        other = ProductVariant.objects.create(base=self.paint, name='Off White', sku='BL-OW')
        InventoryItem.objects.create(business=self.business, inventory=self.business.inventory_glance,
                                     product=other, quantity=0, quantity_on_hand=0)
        found = {row['label']: row for row in self.client.get(
            '/backlog-work/lookup/variants/', {'q': 'emulsion', 'rows': '1', 'all': '1'}).json()}
        self.assertEqual(found['Weather Emulsion (Primer X)']['stock_row'], 'none')
        self.assertEqual(found['Weather Emulsion (Off White)']['stock_row'], 'uncounted')
        self.assertNotIn('stock_row', found['Weather Emulsion (Sweet White)'])
        # A counted item says the day of its count (register BD5).
        counted = InventoryItem.objects.get(business=self.business, product__name='Sweet White')
        self.assertEqual(found['Weather Emulsion (Sweet White)'].get('counted_at'),
                         local_day(counted.stock_counted_at).isoformat() if counted.stock_counted_at else None)
        # Never a figure.
        self.assertNotIn('50', str(found))
        # A stock page's picker says nothing about it: a stock line makes the row.
        plain = self.client.get('/backlog-work/lookup/variants/', {'q': 'emulsion', 'all': '1'}).json()
        self.assertTrue(all('stock_row' not in row for row in plain))
