"""Hold the shipping mail until the parcel has a tracking number.

Shipping apps usually buy the label after the Delivery Note was submitted,
so the shipping mail (the invoice mail "shipped, invoice attached", or the
Delivery Note mail when no invoice follows) would go out without tracking.

When a channel's branding sets ``shipping_mail_wait_hours``, that mail is held
and a comment is left on the Delivery Note. It is sent by ``release`` as soon
as a tracking number or URL is set (shipping apps call it after writing the
tracking back; a manual edit of the Delivery Note triggers it too), or by
``release_overdue`` once the wait time has passed. Shipping methods listed in
``shipping_methods_without_tracking`` (pickup, own delivery) are never held.
"""

import frappe
from frappe.utils import add_to_date, cint, now_datetime

from ecommerce_integrations.ecommerce_integrations.doctype.ecommerce_channel_branding.ecommerce_channel_branding import (
	TRACKING_NO_FIELDS,
	TRACKING_URL_FIELDS,
	get_branding_for_doc,
	get_shipment_info,
)

DELIVERY_NOTE_MAIL = "Ecommerce Delivery Note"
INVOICE_MAIL = "Ecommerce Sales Invoice"
SHIPPING_NOTIFICATIONS = frozenset({DELIVERY_NOTE_MAIL, INVOICE_MAIL})
HELD_MARKER = "Shipping mail held until a tracking number is set."
MAX_AGE_DAYS = 7


def is_forced(doc) -> bool:
	return bool(getattr(getattr(doc, "flags", None), "send_shipping_mail", False))


def awaits_tracking(doc, brand: dict) -> bool:
	"""True if the shipping mail for ``doc`` should wait for a tracking number."""
	if not cint(brand.get("shipping_mail_wait_hours")) or is_forced(doc):
		return False
	if doc.doctype == "Sales Invoice" and doc.get("is_return"):
		return False
	info = get_shipment_info(doc)
	if not info["delivery_note"] or info["tracking_no"] or info["tracking_url"]:
		return False
	method = (_shipping_method(doc) or "").strip().lower()
	no_tracking = {
		m.strip().lower() for m in (brand.get("shipping_methods_without_tracking") or "").splitlines() if m.strip()
	}
	return not (method and method in no_tracking)


def hold(doc) -> None:
	"""Leave a marker on the Delivery Note so ``release_overdue`` finds it.

	Untranslated on purpose: writer and background job may run in different languages."""
	delivery_note = get_shipment_info(doc)["delivery_note"]
	if delivery_note and not _held(delivery_note):
		frappe.get_doc("Delivery Note", delivery_note).add_comment("Info", HELD_MARKER)


def release(delivery_note: str) -> None:
	"""Send the held shipping mail for ``delivery_note`` (once) and pass its
	tracking number on to Shopware."""
	if not _held(delivery_note) or frappe.db.get_value("Delivery Note", delivery_note, "docstatus") != 1:
		return
	dn = frappe.get_doc("Delivery Note", delivery_note)
	tracking_no = get_shipment_info(dn)["tracking_no"]
	if tracking_no:
		from ecommerce_integrations.shopware6.status_sync import add_tracking_codes

		add_tracking_codes(delivery_note, tracking_no)

	invoices = frappe.get_all(
		"Sales Invoice",
		filters=[
			["Sales Invoice Item", "delivery_note", "=", delivery_note],
			["docstatus", "=", 1],
			["is_return", "=", 0],
		],
		pluck="name",
		distinct=True,
	)
	if invoices:
		for name in invoices:
			_send(INVOICE_MAIL, frappe.get_doc("Sales Invoice", name))
		return

	from ecommerce_integrations.ecommerce_integrations.channel_aware_notification import _new_invoice_follows

	if not _new_invoice_follows(dn):  # otherwise the invoice mail follows, with tracking
		_send(DELIVERY_NOTE_MAIL, dn)


def on_delivery_note_update_after_submit(doc, method=None):
	"""A tracking number entered by hand on the submitted Delivery Note."""
	if any(doc.get(f) and doc.has_value_changed(f) for f in TRACKING_URL_FIELDS + TRACKING_NO_FIELDS if doc.meta.has_field(f)):
		frappe.enqueue(release, delivery_note=doc.name, queue="short", enqueue_after_commit=True)


def release_overdue() -> None:
	"""Hourly: send held mails whose wait time has passed, tracking or not."""
	since = add_to_date(now_datetime(), days=-MAX_AGE_DAYS)
	held = frappe.get_all(
		"Comment",
		filters={
			"reference_doctype": "Delivery Note",
			"comment_type": "Info",
			"content": ("in", _marker_texts()),
			"creation": (">", since),
		},
		fields=["reference_name", "creation"],
	)
	for row in held:
		try:
			dn = frappe.get_doc("Delivery Note", row.reference_name)
			hours = cint(get_branding_for_doc(dn).get("shipping_mail_wait_hours")) or 24
			if add_to_date(row.creation, hours=hours) <= now_datetime():
				release(row.reference_name)
				frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(f"Held shipping mail for {row.reference_name}", "Shipping Mail")


def _send(notification_name: str, doc) -> None:
	if _mail_sent(doc) or not frappe.db.get_value("Notification", notification_name, "enabled"):
		return
	doc.flags.send_shipping_mail = True
	frappe.get_doc("Notification", notification_name).send(doc)


def _mail_sent(doc) -> bool:
	return bool(frappe.db.exists("Communication", {
		"reference_doctype": doc.doctype,
		"reference_name": doc.name,
		"communication_type": "Automated Message",
	}))


def _held(delivery_note: str) -> bool:
	return bool(frappe.db.exists("Comment", {
		"reference_doctype": "Delivery Note",
		"reference_name": delivery_note,
		"comment_type": "Info",
		"content": ("in", _marker_texts()),
	}))


def _marker_texts() -> list[str]:
	return list({HELD_MARKER, frappe._(HELD_MARKER)})


def _shipping_method(doc) -> str:
	field = "against_sales_order" if doc.doctype == "Delivery Note" else "sales_order"
	sales_order = next((r.get(field) for r in doc.get("items") or [] if r.get(field)), None)
	if not sales_order or not frappe.get_meta("Sales Order").has_field("shopware_shipping_method"):
		return ""
	return frappe.db.get_value("Sales Order", sales_order, "shopware_shipping_method") or ""
