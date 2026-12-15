"""Install ``ecommerce_delivery_hint`` and ``ecommerce_carrier_data_optout``.

Both sit next to the customer comment on Sales Order, Delivery Note and
Pick List (see ``ecommerce_integrations/customer_comment.py``). Idempotent.
"""


def execute() -> None:
	from ecommerce_integrations.ecommerce_integrations.customer_comment import setup_custom_fields

	setup_custom_fields()
