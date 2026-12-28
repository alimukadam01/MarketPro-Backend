from django.db import models, transaction as db_transaction
from django.db.models.functions import Coalesce, TruncDate
from calendar import monthrange
from datetime import date, datetime, timedelta
from django.conf import settings
from django.utils import timezone
from django.utils.text import slugify

# Create your models here.


class BaseQuerySet(models.QuerySet):

    def for_business(self, business_id):
        return self.filter(business_id=business_id)

    def in_period(self, days):
        # timezone.now() is aware, so this compares like with like. A naive
        # datetime here would be read as UTC and shift the window.
        start = timezone.now() - timedelta(days=days)
        return self.filter(created_at__gte=start)

    def in_range(self, date_lookup, date_from, date_to):
        """
        An inclusive window between two absolute dates.

        The caller passes the whole lookup, because only the app that owns the
        model knows the field's type. A DateTimeField needs '<field>__date' so
        the day is decided in Asia/Karachi rather than UTC; a DateField takes
        the bare name, and '__date' on one raises FieldError.

        Not the same thing as in_period(days), which is relative to now and
        always reads created_at.
        """
        return self.filter(**{
            f'{date_lookup}__gte': date_from,
            f'{date_lookup}__lte': date_to,
        })

    def filter_optional(self, **kwargs):
        """
        Applies only the kwargs whose value is not None, so a caller can pass
        every filter it supports and let the unset ones fall away.

        None means 'not filtered'. Matching a NULL column has to be asked for
        explicitly with an __isnull lookup.
        """
        return self.filter(**{
            key: value for key, value in kwargs.items() if value is not None
        })

    def monthly_trend(self, business_id, field):
        """
        A value per day for the current month, zero on the days with none.

        `field` is anything Sum() takes - a column name, or an expression.
        """
        today = timezone.localdate()
        year = today.year
        month = today.month

        # 1. Get correct number of days in the month
        _, days_in_month = monthrange(year, month)

        # 2. Aggregate sales by date
        qs = (
            self
            .for_business(business_id)
            .filter(
                created_at__year=year,
                created_at__month=month
            )
            .annotate(day=TruncDate("created_at"))
            .values("day")
            .annotate(total=models.Sum(field))
        )

        # 3. Convert queryset to lookup map
        sales_map = {
            item["day"]: float(item["total"])
            for item in qs
        }

        # 4. Build full month result
        result = []

        for day_num in range(1, days_in_month + 1):
            current_date = date(year, month, day_num)

            if current_date > today:
                total_sales = 0.0
            else:
                total_sales = sales_map.get(current_date, 0.0)

            result.append({
                "day": current_date.isoformat(),
                "value": total_sales
            })

        return result


class City(models.Model):

    name = models.CharField(max_length=256)
    postal_code = models.CharField(max_length=256)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name}"


class Category(models.Model):

    name = models.CharField(max_length=256)
    desc = models.CharField(max_length=1000, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name}"


class Unit(models.Model):

    name = models.CharField(max_length=256)
    abv = models.CharField(max_length=256, null=True, blank=True)

    def __str__(self):
        return f"{ self.name }"


class Business(models.Model):

    name = models.CharField(max_length=256)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="businesses"
    )
    phone = models.CharField(max_length=256)
    address = models.TextField(null=True, blank=True)
    logo = models.ImageField(
        upload_to="business_logos/", null=True, blank=True)
    sku_counter = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=False)

    def __str__(self):
        return f"{ self.name }"


DEFAULT_BRAND_COLOR = '#7C3AED'
MAX_TERMS_LENGTH = 1500


class InvoiceSettings(models.Model):
    """How a business's invoice PDF looks. Presentation only: nothing here is
    written to an invoice, and the PDF works out what to show when printed.
    Created with each new business, and lazily for older ones (`for_business`).
    """
    business = models.OneToOneField(
        Business, models.CASCADE, related_name='invoice_settings')
    brand_color = models.CharField(max_length=7, default=DEFAULT_BRAND_COLOR)
    show_logo = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def for_business(cls, business):
        settings_row, _ = cls.objects.get_or_create(business=business)
        return settings_row

    def __str__(self):
        return f"Invoice settings for {self.business.name}"


class InvoiceTerms(models.Model):
    """One version of a business's terms and conditions. An invoice prints the
    version with the latest `applies_from` on or before its date_issued
    (Karachi date); see root/business_settings.py. `text` is the English
    terms, `text_ur` the Urdu ones (owner, 2026-12-28: the invoice prints Urdu
    on the left half, English on the right; one alone takes the full width).
    Both empty means "no terms from this date"."""
    business = models.ForeignKey(
        Business, models.CASCADE, related_name='invoice_terms')
    applies_from = models.DateField()
    text = models.TextField(blank=True, default='',
                            max_length=MAX_TERMS_LENGTH)
    text_ur = models.TextField(blank=True, default='',
                               max_length=MAX_TERMS_LENGTH)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.SET_NULL, null=True, blank=True,
        related_name='+')
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.SET_NULL, null=True, blank=True,
        related_name='+')

    class Meta:
        ordering = ['applies_from']
        constraints = [
            models.UniqueConstraint(
                fields=['business', 'applies_from'],
                name='invoice_terms_one_per_day'),
        ]

    def __str__(self):
        return f"Terms from {self.applies_from} for {self.business.name}"


class Employee(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='emp_records')
    business = models.ForeignKey(
        Business, models.CASCADE, related_name='emp_records')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, models.CASCADE)

    class Meta:
        unique_together = [("business", "user")]


class BusinessConfig(models.Model):
    business = models.OneToOneField(
        Business, models.CASCADE, related_name='config')
    sales = models.BooleanField(default=True)
    purchases = models.BooleanField(default=True)
    projects = models.BooleanField(default=False)
    inventory = models.BooleanField(default=True)
    returned_items = models.BooleanField(default=True)
    quotations = models.BooleanField(default=True)
    accounting = models.BooleanField(default=False)
    # Paid add-on, off until it is bought. This flag is not optional: an admin's
    # permissions are derived from this model, and any module in
    # EmployeeAccess.all_modules without a field here is granted unconditionally.
    targets = models.BooleanField(default=False)
    # Services (service invoices from workers). Off for every business until
    # the owner turns it on (Services plan, P5).
    services = models.BooleanField(default=False)

    def __str__(self):
        return f"Config for {self.business.name}"


class EmployeeAccess(models.Model):
    """
    Stores per-module CRUD permissions for an employee within a specific business.
    Admins always have full access; this model only applies to role='employee' users.

    permissions JSON structure:
    {
        "sales":         {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "purchases":     {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "inventory":     {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "products":      {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "customers":     {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "suppliers":     {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "people":        {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "locations":     {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "expenses":      {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "projects":      {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "quotations":    {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "returned_items":{"view": bool, "create": bool, "edit": bool, "delete": bool},
        "accounting":    {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "targets":       {"view": bool, "create": bool, "edit": bool, "delete": bool},
        "services":      {"view": bool, "create": bool, "edit": bool, "delete": bool},
    }
    """

    all_modules = [
        "sales",
        "purchases",
        "inventory",
        "products",
        "customers",
        "suppliers",
        # The People list and person page; only `people.delete` deletes a
        # person. customers / suppliers now cover each side of it.
        "people",
        "locations",
        "expenses",
        "projects",
        "quotations",
        "returned_items",
        "backlog_entries",
        "accounting",
        "targets",
        # Jobs, worker rates and service invoices (Services plan, Q11).
        "services",
    ]

    employee = models.OneToOneField(
        Employee, on_delete=models.CASCADE, related_name="access")
    permissions = models.JSONField(default=dict)

    def __str__(self):
        return f"{self.employee.user.email} @ {self.employee.business.name}"


### the counter-sale customer every business is given, matched by name when a
### walk-in invoice is downloaded so the buyer can be captured then.
### The client matches the same string — inventrify-client-react/services/utils.js,
### WALK_IN_CUSTOMER_NAME. Changing it here without changing it there turns walk-in
### detection off.
WALK_IN_CUSTOMER_NAME = "Walk-In Customer"


class PersonQuerySet(BaseQuerySet):
    pass


class Person(models.Model):
    """
    One person or firm the business deals with (People plan, register #29).

    Customer and Supplier are roles a person plays: each is a small record
    pointing here, and keeps its own id, so every invoice, receipt, project,
    target and audit row that names a customer or supplier is unchanged. The
    details - name, phone, city and the rest - live here, once, however many
    roles the person has. A person can also have no role at all.
    """

    business = models.ForeignKey(
        Business, models.CASCADE, related_name='people')
    name = models.CharField(max_length=256)
    phone = models.CharField(max_length=256, null=True, blank=True)
    email = models.EmailField(null=True, blank=True)
    address = models.TextField(null=True, blank=True)
    # Required by the forms, optional here: suppliers never had a city, so
    # the ones carried over from before People have none (register S5).
    city = models.ForeignKey(
        City, models.DO_NOTHING, null=True, blank=True)
    business_name = models.CharField(max_length=256, null=True, blank=True)
    notes = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = PersonQuerySet.as_manager()

    def __str__(self):
        return self.name


# The details that live on Person, which the roles still accept on create and
# read through (PersonDetails below).
PERSON_FIELDS = ('name', 'phone', 'email', 'address', 'city',
                 'business_name', 'notes')


class RoleManager(models.Manager):
    """
    create() for a role still takes the person's details, as it did when they
    lived on the role, and makes the Person first. Pass `person` to give an
    existing person the role instead.
    """

    def create(self, **kwargs):
        if 'person' in kwargs or 'person_id' in kwargs:
            return super().create(**kwargs)
        details = {key: kwargs.pop(key) for key in
                   (*PERSON_FIELDS, 'city_id') if key in kwargs}
        business = kwargs.get('business')
        business_id = kwargs.get('business_id') or getattr(business, 'id', None)
        with db_transaction.atomic():
            kwargs['person'] = Person.objects.create(
                business_id=business_id, **details)
            return super().create(**kwargs)


class PersonDetails:
    """
    A role reads its person's details as its own, so customer.name keeps
    meaning what it always did. Read-only: change details on the person.
    """

    name = property(lambda self: self.person.name)
    phone = property(lambda self: self.person.phone)
    email = property(lambda self: self.person.email)
    address = property(lambda self: self.person.address)
    city = property(lambda self: self.person.city)
    city_id = property(lambda self: self.person.city_id)
    business_name = property(lambda self: self.person.business_name)
    notes = property(lambda self: self.person.notes)

    @property
    def opening_balance(self):
        """
        The person's opening balances that count on this role's side of the
        khaata, netted (accounts.models.OpeningNet), or None. Reads
        person.opening_balances, so prefetch it for a list.
        """
        from accounts.models import OpeningNet
        return OpeningNet.of(
            row for row in self.person.opening_balances.all()
            if row.pool_side == self.SIDE)


class PartyRole(PersonDetails, models.Model):
    """
    What every role of a Person shares (khaata engine plan, section 3): the
    link to its one person, the business, active or not, and its dates.

    A role LINKS to the person rather than inheriting Person as a table:
    table inheritance would give each role its own person row, so a firm
    that is both customer and supplier would become two people with two
    khaatas. Each role reads its person's details (PersonDetails) and says
    which side of the person's khaata its documents sit on; the types it may
    record are in accounts.khaata.types (owner = KIND).
    """

    # Set by each role.
    KIND = None     # 'customer', 'supplier'
    LABEL = None    # what the screens call it
    SIDE = None     # 'receivable' | 'payable': where its documents sit

    person = models.OneToOneField(
        Person, models.CASCADE, related_name='%(class)s')
    business = models.ForeignKey(
        Business, models.CASCADE, related_name='%(class)ss')
    # Off: kept with all its history, but no longer offered for new
    # documents. A role is never deleted on its own (register R4, R13).
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class CustomerQuerySet(BaseQuerySet):
    pass


class CustomerManager(RoleManager):

    def get_queryset(self):
        return CustomerQuerySet(self.model)

    def total_customers(self, business_id, num_days=None):

        if num_days:
            return self.get_queryset().for_business(business_id).in_period(num_days).count()

        return self.get_queryset().for_business(business_id).count()

    def create_walk_in(self, business_id):
        """
        The counter sale. Every business gets one so an invoice can be raised
        before the buyer is known; their details are captured later, when the
        invoice is downloaded.

        Returns None when there is no city to attach it to — the business is
        still created, it just has no placeholder, which is the same position
        as a business that predates this.
        """
        # Customer.city is NOT NULL and City is a global table with no default
        # and no business scoping, so the placeholder is pinned to the lowest
        # id. It is never displayed: the buyer's real city is captured on the
        # customer this one is replaced by.
        city_id = City.objects.order_by('id').values_list('id', flat=True).first()
        if not city_id:
            return None

        existing = self.get_queryset().filter(
            business_id=business_id, person__name=WALK_IN_CUSTOMER_NAME).first()
        if existing:
            return existing
        return self.create(business_id=business_id,
                           name=WALK_IN_CUSTOMER_NAME, city_id=city_id)


class Customer(PartyRole):
    """
    The customer role of a Person: who sales invoices and projects name. Its
    details (name, phone, city...) are the person's.
    """

    KIND = 'customer'
    LABEL = 'Customer'
    SIDE = 'receivable'

    objects = CustomerManager()

    def __str__(self):
        return f"{self.person.email}"


class LocationQuerySet(BaseQuerySet):
    pass


class LocationManager(models.Manager):

    def get_queryset(self):
        return LocationQuerySet(self.model)

    def total_locations(self, business_id):
        return self.get_queryset().for_business(business_id).count()


class Location(models.Model):

    business = models.ForeignKey(
        Business, models.CASCADE, related_name='locations'
    )
    name = models.CharField(max_length=256)
    address = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    # Where stock lands when nothing names a location: purchases, sales,
    # returns, counts and imports all move the default (plans/location-stock.md).
    # At most one per business; moved with inventory.locations.make_default.
    is_default = models.BooleanField(default=False)

    objects = LocationManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['business'], condition=models.Q(is_default=True),
                name='one_default_location_per_business'),
        ]

    def __str__(self):
        return f"{self.name}"


class ProductQuerySet(BaseQuerySet):
    pass


class ProductManager(models.Manager):

    def get_queryset(self):
        return ProductQuerySet(self.model)

    def total_products(self, business_id, num_days=None):

        if num_days:
            return self.get_queryset().for_business(business_id).in_period(num_days).count()

        return self.get_queryset().for_business(business_id).count()


class ProductVariantType(models.Model):
    name = models.CharField(max_length=256)

    def __str__(self):
        return self.name


class Product(models.Model):
    business = models.ForeignKey(
        Business, models.CASCADE, related_name='products')
    name = models.CharField(max_length=256)
    code = models.CharField(max_length=256, null=True, blank=True)
    desc = models.TextField(null=True, blank=True)
    unit = models.ForeignKey(Unit, models.DO_NOTHING)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ProductManager()

    def __str__(self):
        return f"{self.name}"


class ProductVariant(models.Model):

    name = models.CharField(max_length=256, null=True, blank=True)
    base = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name='variants')
    sku = models.CharField(max_length=256)
    attributes = models.JSONField(default=dict, blank=True, null=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.base.name} - {self.name}"


class ProductField(models.Model):
    """An extra detail some products ask for on every invoice line: Urban
    Paints' colour code. It describes the sale, not the stock - a detail that
    changes what is stocked is a variant instead.

    Defined once per business in Django admin; the shop ticks it on the
    products that need it (ProductFieldLink). Never deleted once in use, only
    retired with is_active, so old invoice lines keep their meaning.
    """

    TEXT = 'text'
    NUMBER = 'number'
    TYPE_CHOICES = [(TEXT, 'Text'), (NUMBER, 'Number')]

    business = models.ForeignKey(
        Business, models.CASCADE, related_name='product_fields')
    label = models.CharField(max_length=64)
    # Stable name for code and imports. Filled from the label when left blank.
    key = models.SlugField(max_length=64, blank=True)
    field_type = models.CharField(max_length=16, choices=TYPE_CHOICES, default=TEXT)
    is_active = models.BooleanField(
        default=True,
        help_text='Untick to retire the field. It cannot be deleted while a '
                  'product asks for it.')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('business', 'key')]
        ordering = ['label']

    def save(self, *args, **kwargs):
        if not self.key:
            self.key = slugify(self.label).replace('-', '_')[:64]
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.label} ({self.business})"


class ProductFieldLink(models.Model):
    """A product asking for an extra field. On the base product, so every
    variant of it - the quarter and the gallon - asks."""

    SALE = 'sale'
    PURCHASE = 'purchase'
    BOTH = 'both'
    APPLIES_TO_CHOICES = [(SALE, 'Sales'), (PURCHASE, 'Purchases'), (BOTH, 'Both')]

    product = models.ForeignKey(
        Product, models.CASCADE, related_name='field_links')
    # PROTECT: a field some product asks for cannot be deleted; retire it.
    field = models.ForeignKey(
        ProductField, models.PROTECT, related_name='links')
    applies_to = models.CharField(
        max_length=16, choices=APPLIES_TO_CHOICES, default=SALE)
    required = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('product', 'field')]

    def asks_on(self, side):
        """side is 'sale' or 'purchase'."""
        return self.applies_to in (side, self.BOTH)

    def __str__(self):
        return f"{self.product} asks {self.field.label}"


class BaseItem(models.Model):

    business = models.ForeignKey(Business, models.CASCADE)
    product = models.ForeignKey(
        ProductVariant, models.CASCADE, null=True, blank=True)
    quantity = models.IntegerField(default=0)
    track_code = models.CharField(max_length=256, null=True, blank=True)
    notes = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class SupplierQuerySet(BaseQuerySet):
    pass


class SupplierManager(RoleManager):

    def get_queryset(self):
        return SupplierQuerySet(self.model)

    def total_suppliers(self, business_id, num_days=None):

        if num_days:
            return self.get_queryset().for_business(business_id).in_period(num_days).count()

        return self.get_queryset().for_business(business_id).count()


class Supplier(PartyRole):
    """
    The supplier role of a Person: who purchase invoices and quotations name.
    Its details (name, business name, phone...) are the person's.

    Suppliers had no date before People. Carried-over ones were given the
    audit log's creation time, else their first purchase invoice's date, else
    the day of the migration (register S6). updated_at came with the shared
    role template; existing rows start at the migration's time.
    """

    KIND = 'supplier'
    LABEL = 'Supplier'
    SIDE = 'payable'

    objects = SupplierManager()

    def __str__(self):
        return f"{self.person.business_name}: {self.person.name}"


class WorkerQuerySet(BaseQuerySet):
    pass


class WorkerManager(RoleManager):

    def get_queryset(self):
        return WorkerQuerySet(self.model)


class Worker(PartyRole):
    """
    The worker role of a Person: who does a job for the business and sends a
    service invoice for it - the polish man, the carpenter (Services plan,
    Phase I). The business owes a worker, so its documents sit on the payable
    side, as a supplier's do. Its details are the person's.
    """

    KIND = 'worker'
    LABEL = 'Worker'
    SIDE = 'payable'

    objects = WorkerManager()

    def __str__(self):
        return f"{self.person.name}"


class ExpenseQuerySet(BaseQuerySet):

    def with_expense_date(self):
        """
        Annotates `expense_date`: the day the money went out.

        That is the date on the expense's mirrored Transaction, which the user
        picks and may backdate. An expense with no transaction (older than the
        accounting module) falls back to the day it was recorded. The list,
        the dashboard, the trend, targets and the profit estimate all date an
        expense by this, so a backdated expense lands in one month everywhere
        - it used to be the month it was typed in some places and the month
        it was paid in others.
        """
        return self.annotate(expense_date=Coalesce(
            'transaction_record__date', TruncDate('created_at')))


class ExpenseManager(models.Manager):

    def get_queryset(self):
        return ExpenseQuerySet(self.model)

    def total_expenses(self, business_id, num_days=None):

        if num_days:
            return self.get_queryset().for_business(business_id).in_period(num_days).count()

        return self.get_queryset().for_business(business_id).count()

    def total_expense_amount(self, business_id, num_days=None):
        queryset = self.get_queryset().for_business(business_id)

        if num_days:
            queryset = queryset.in_period(num_days)

        return queryset.aggregate(total=models.Sum("amount"))["total"] or 0

    def expense_amount_in_range(self, business_id, date_from, date_to,
                                category=None):
        """
        The absolute-window sibling of total_expense_amount, written for the
        targets module. Dated by the day the money went out
        (ExpenseQuerySet.with_expense_date).
        """
        return (
            self.get_queryset()
            .for_business(business_id)
            .with_expense_date()
            .in_range('expense_date', date_from, date_to)
            .filter_optional(category=category)
            .aggregate(value=models.Sum('amount'))['value'] or 0
        )

    def monthly_expenses_trend(self, business_id):
        """A value per day for the current month, by the day each expense was
        paid. BaseQuerySet.monthly_trend reads created_at, so not that."""
        today = timezone.localdate()
        _, days_in_month = monthrange(today.year, today.month)
        first, last = today.replace(day=1), today.replace(day=days_in_month)
        totals = dict(
            self.get_queryset()
            .for_business(business_id)
            .with_expense_date()
            .in_range('expense_date', first, last)
            .values('expense_date')
            .annotate(total=models.Sum('amount'))
            .values_list('expense_date', 'total')
        )
        return [
            {"day": day.isoformat(),
             "value": 0.0 if day > today else float(totals.get(day) or 0)}
            for day in (first + timedelta(days=n) for n in range(days_in_month))
        ]


class Expense(models.Model):

    CATEGORY_CHOICES = [
        ("kiraya", "Rent (Kiraya)"),
        ("bijli", "Electricity (Bijli)"),
        ("tankhwa", "Salaries (Tankhwa)"),
        ("transport", "Transport"),
        ("mutafarriq", "Miscellaneous (Mutafarriq)"),
        ("invoice_extra_charge", "Invoice Extra Charge"),
    ]

    # Salaries are recorded as an expense in this category rather than as their
    # own transaction type, but the daily summary still reports them on their
    # own line (BRD 6.9). Named here so the reporting code does not carry a
    # bare string.
    SALARY_CATEGORY = "tankhwa"

    # Made by the system, one per extra charge on a sales invoice, and kept in
    # step with it by sales.utils.sync_charge_expenses. Never offered in the
    # expense form, and never edited or deleted on its own: the invoice owns it.
    INVOICE_CHARGE_CATEGORY = "invoice_extra_charge"

    business = models.ForeignKey(
        Business, on_delete=models.CASCADE, related_name='expenses')
    name = models.CharField(max_length=256)
    category = models.CharField(
        max_length=256, choices=CATEGORY_CHOICES, null=True, blank=True)
    desc = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    amount = models.FloatField(default=0)
    # Set only on an invoice-extra-charge expense: the sales invoice whose
    # charge it pays out. A string reference, because sales imports root.
    # CASCADE, so deleting the invoice takes its charge expenses with it.
    sales_invoice = models.ForeignKey(
        'sales.SalesInvoice', on_delete=models.CASCADE,
        null=True, blank=True, related_name='charge_expenses')

    objects = ExpenseManager()

    def get_expense_date(self):
        """The day the money went out (see ExpenseQuerySet.with_expense_date),
        from the annotation when the row has it."""
        annotated = self.__dict__.get('expense_date')
        if annotated is not None:
            return annotated
        transaction = getattr(self, 'transaction_record', None)
        if transaction is not None:
            return transaction.date
        from root.utils import local_date
        return local_date(self.created_at)

    @property
    def is_invoice_charge(self):
        """True when an invoice owns this expense and keeps it in sync."""
        return bool(self.sales_invoice_id)
