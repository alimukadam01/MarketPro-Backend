from django.apps import AppConfig


class ServicesConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'services'

    def ready(self):
        # The money mirror of a payment, and the rebuild when a service
        # invoice changes.
        import services.signals  # noqa: F401
        # A service invoice line's cost, plugged into the stock cost walk:
        # inventory never imports this app.
        from .costing import register
        register()
