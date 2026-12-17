from django.apps import AppConfig
from django.db.models.signals import post_delete, post_save


class CustomerConfig(AppConfig):
    name = "customer"

    def ready(self):
        """
        Invalidate cached customer groups whenever a customer or profile changes.
        """
        from apartment_application_service.models import bulk_write
        from customer.api.sales.views import invalidate_customer_groups
        from customer.models import Customer
        from users.models import Profile

        for signal in (post_save, post_delete, bulk_write):
            for model in (Customer, Profile):
                signal.connect(
                    invalidate_customer_groups,
                    sender=model,
                    dispatch_uid=f"customer_groups_{model.__name__}_{id(signal)}",
                )
