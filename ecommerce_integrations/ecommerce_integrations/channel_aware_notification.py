"""Override Frappe's Notification class to use channel-specific email settings.

When a notification fires for a Sales Order / Delivery Note / Sales Invoice
that has an ecommerce_sales_channel_name, we look up the channel's
Ecommerce Channel Branding and override:
  - sender (Email Account) — routed by doctype: invoice-related docs use
    ``outgoing_email_account_invoice``, everything else (orders, delivery notes)
    uses ``outgoing_email_account``. Each falls back to the other if empty.
  - sender_full_name
  - bcc (append channel-specific BCC)
  - subject — when the branding has a non-empty per-kind subject field
    (``email_acknowledgment_subject`` / ``email_confirmation_subject`` /
    ``email_invoice_subject``), it replaces the notification's default subject.
    Mapping is keyed by Notification name in ``SUBJECT_FIELD_BY_NOTIFICATION``.
  - language (frappe.local.lang + doc.language for both subject/body
    rendering and PDF attachment)
  - E-Invoice (when ``enable_einvoice`` is on AND doc is a Sales Invoice):
    embed the XRechnung/ZUGFeRD XML into the PDF (via eu_einvoice's
    ``attach_xml_to_pdf``) and additionally attach the raw XML as a separate
    file. Both happen by wrapping ``frappe.attach_print`` for the duration of
    the send and by extending ``get_attachment`` to include the XML file.

Registered via `override_doctype_class` in hooks.py.
"""

import frappe
from frappe.email.doctype.notification.notification import Notification

from ecommerce_integrations.ecommerce_integrations.ecommerce_custom_fields import STOREFRONT_SHOPWARE
from ecommerce_integrations.ecommerce_integrations.shipping_mail import SHIPPING_NOTIFICATIONS, awaits_tracking, hold

from ecommerce_integrations.ecommerce_integrations.doctype.ecommerce_channel_branding.ecommerce_channel_branding import (
	get_branding,
)


_UNSET = object()

# Documents that should be sent through the invoice email account.
INVOICE_DOCTYPES = frozenset({
	"Sales Invoice",
	"Payment Entry",
	"Payment Request",
	"Dunning",
	"Credit Note",
})

# Map shipped Notification names to the branding field that overrides their subject.
# A non-empty value on the branding doc replaces the notification's subject template,
# so each channel can phrase its own subject (still rendered as Jinja against `doc`).
SUBJECT_FIELD_BY_NOTIFICATION = {
	"Ecommerce Order Acknowledgment": "email_acknowledgment_subject",
	"Ecommerce Order Confirmation": "email_confirmation_subject",
	"Ecommerce Sales Invoice": "email_invoice_subject",
}


INVOICE_NOTIFICATION = "Ecommerce Sales Invoice"
CREDIT_NOTE_SUBJECT = '{{ _("Credit Note") }} {{ doc.name }}'


# Customer-facing notifications shipped as fixtures.
CUSTOMER_NOTIFICATIONS = frozenset({
	"Ecommerce Order Acknowledgment",
	"Ecommerce Order Confirmation",
	"Ecommerce Delivery Note",
	"Ecommerce Sales Invoice",
})
ORDER_NOTIFICATIONS = frozenset({"Ecommerce Order Acknowledgment", "Ecommerce Order Confirmation"})


def _skip(notification_name: str, doc, brand: dict) -> bool:
	"""Keep customers at one mail per step: Shopware may confirm the order
	itself, and a shipment that gets an automatic invoice is announced by the
	invoice mail ("shipped, invoice attached") instead of a separate one."""
	if notification_name not in CUSTOMER_NOTIFICATIONS or not hasattr(doc, "get"):
		return False
	if brand.get("suppress_customer_emails"):
		return True
	if doc.get("ecommerce_source") != STOREFRONT_SHOPWARE:
		return False
	setting = lambda f: frappe.db.get_single_value("Shopware Setting", f)
	if notification_name in ORDER_NOTIFICATIONS:
		return bool(setting("shopware_sends_order_confirmation"))
	if notification_name == "Ecommerce Delivery Note":
		return (
			bool(setting("auto_create_invoice_on_shipment"))
			and not doc.get("skip_auto_invoice")
			and not getattr(getattr(doc, "flags", None), "send_shipping_mail", False)
			and _new_invoice_follows(doc)
		)
	return False


def _new_invoice_follows(doc) -> bool:
	"""True if the automatic invoice will be created for this Delivery Note:
	it has a Sales Order and nothing bills it yet. A partial shipment gets its
	own invoice; only an order billed directly gets no new one, so its shipment
	needs its own mail."""
	from ecommerce_integrations.shopware6.status_sync import find_existing_invoice

	items = doc.get("items") or []
	sales_order = items[0].get("against_sales_order") if items else None
	return bool(sales_order) and not find_existing_invoice(doc.name, sales_order)


def _already_sent(doc, subject_template: str, language: str | None = None) -> bool:
	"""Order mails fire on a status change. Cancelling a Delivery Note sets the
	order back to "To Deliver and Bill", which must not confirm it again.
	The subject is rendered in the language it was sent in, so it matches."""
	original_lang = frappe.local.lang
	try:
		if language:
			frappe.local.lang = language
		subject = frappe.render_template(subject_template or "", {"doc": doc})
	except Exception:
		return False
	finally:
		frappe.local.lang = original_lang
	return bool(subject) and bool(frappe.db.exists("Communication", {
		"reference_doctype": doc.doctype,
		"reference_name": doc.name,
		"communication_type": "Automated Message",
		"subject": subject,
	}))


def _resolve_channel_name(doc) -> str:
	"""Branding name for sender routing, see ``resolve_branding_name``."""
	from ecommerce_integrations.ecommerce_integrations.doctype.ecommerce_channel_branding.ecommerce_channel_branding import (
		resolve_branding_name,
	)

	return resolve_branding_name(doc) if hasattr(doc, "get") else ""


class ChannelAwareNotification(Notification):
	def send(self, doc):
		channel_name = _resolve_channel_name(doc)
		brand = get_branding(channel_name)
		if _skip(self.name, doc, brand):
			return
		if self.name in SHIPPING_NOTIFICATIONS and awaits_tracking(doc, brand):
			hold(doc)
			return
		if self.name in ORDER_NOTIFICATIONS:
			field = SUBJECT_FIELD_BY_NOTIFICATION.get(self.name)
			if _already_sent(doc, (brand.get(field) or "").strip() or self.subject, brand.get("language")):
				return

		if not channel_name:
			return super().send(doc)

		email_account = _resolve_email_account(brand, doc.doctype)
		sender_name = brand.get("sender_name") or ""
		bcc_email = brand.get("bcc_email") or ""
		language = brand.get("language") or ""
		einvoice_active = (
			bool(brand.get("enable_einvoice"))
			and doc.doctype == "Sales Invoice"
		)
		subject_field = SUBJECT_FIELD_BY_NOTIFICATION.get(self.name)
		brand_subject = (brand.get(subject_field) or "").strip() if subject_field else ""
		if self.name == INVOICE_NOTIFICATION and doc.get("is_return"):
			# The branding's invoice subject reads "Invoice ..."; a credit note says what it is.
			brand_subject = CREDIT_NOTE_SUBJECT

		if not (email_account or sender_name or bcc_email or language or einvoice_active or brand_subject):
			return super().send(doc)

		original_sender = self.sender
		original_sender_email = self.sender_email
		original_bcc_rows = list(self.recipients or [])
		original_subject = self.subject
		original_lang = frappe.local.lang
		original_doc_lang = doc.get("language") if hasattr(doc, "get") else _UNSET
		original_attach_print = frappe.attach_print if einvoice_active else None

		try:
			if language:
				frappe.local.lang = language
				# attach_print picks up doc.language when rendering Print Format PDFs.
				doc.language = language
			if einvoice_active:
				frappe.attach_print = _einvoice_attach_print(original_attach_print, doc.name)
			if brand_subject:
				self.subject = brand_subject

			# Frappe builds the From header as formataddr((self.sender, self.sender_email)).
			# Override BOTH so the actual sending address comes from the branding-configured
			# account, not from defaults baked into the notification fixture.
			if email_account:
				if not frappe.db.exists("Email Account", email_account):
					frappe.log_error(
						f"Branding for channel '{channel_name}' references missing Email Account "
						f"'{email_account}' (doctype: {doc.doctype}). Falling back to system default.",
						"ChannelAwareNotification",
					)
				else:
					account_email_id = frappe.db.get_value("Email Account", email_account, "email_id")
					self.sender = sender_name or email_account
					if account_email_id:
						self.sender_email = account_email_id
			elif sender_name:
				self.sender = sender_name
			if bcc_email:
				has_bcc = any((r.get("bcc") or "") == bcc_email for r in (self.recipients or []))
				if not has_bcc:
					self.append("recipients", {"bcc": bcc_email})
			return super().send(doc)
		finally:
			self.sender = original_sender
			self.sender_email = original_sender_email
			self.recipients = original_bcc_rows
			self.subject = original_subject
			frappe.local.lang = original_lang
			if original_doc_lang is not _UNSET:
				doc.language = original_doc_lang
			if original_attach_print is not None:
				frappe.attach_print = original_attach_print

	def get_attachment(self, doc) -> list[dict]:
		"""Append the raw E-Invoice XML as a separate attachment when the
		channel has E-Invoice enabled and the document is a Sales Invoice."""
		attachments = super().get_attachment(doc) or []

		channel_name = _resolve_channel_name(doc)
		if not channel_name or doc.doctype != "Sales Invoice":
			return attachments

		brand = get_branding(channel_name)
		if not brand.get("enable_einvoice"):
			return attachments

		try:
			from eu_einvoice.european_e_invoice.custom.sales_invoice import get_einvoice
			xml_bytes = get_einvoice(doc.name)
		except ImportError:
			frappe.log_error(
				"E-Invoice attachment requested but eu_einvoice app is not installed",
				"ChannelAwareNotification E-Invoice",
			)
			return attachments
		except Exception as e:
			frappe.log_error(
				f"E-Invoice XML generation for {doc.name} failed: {e}",
				"ChannelAwareNotification E-Invoice",
			)
			return attachments

		attachments.append({
			"fname": f"{doc.name}.xml",
			"fcontent": xml_bytes,
		})
		return attachments


def _resolve_email_account(brand: dict, doctype: str) -> str:
	"""Pick the right email account for the given doctype.

	Invoice-related docs prefer the dedicated invoice account; everything else
	uses the orders account. Each side falls back to the other when only one
	is configured, so a partially-set-up branding still routes mail somewhere.
	"""
	orders_account = (brand.get("outgoing_email_account") or "").strip()
	invoice_account = (brand.get("outgoing_email_account_invoice") or "").strip()

	if doctype in INVOICE_DOCTYPES:
		return invoice_account or orders_account
	return orders_account or invoice_account


def _einvoice_attach_print(original_fn, invoice_name: str):
	"""Wrap ``frappe.attach_print`` so the Sales Invoice PDF for ``invoice_name``
	gets the ZUGFeRD XML embedded into it.

	All other ``attach_print`` calls (other invoices, other doctypes, other
	docs that just happen to share this notification instance) pass through
	unmodified.
	"""
	def wrapped(*args, **kwargs):
		result = original_fn(*args, **kwargs)
		if not isinstance(result, dict) or not result.get("fcontent"):
			return result

		doctype = kwargs.get("doctype")
		name = kwargs.get("name")
		if doctype is None and args:
			doctype = args[0]
		if name is None and len(args) > 1:
			name = args[1]

		if doctype != "Sales Invoice" or name != invoice_name:
			return result

		fname = result.get("fname") or ""
		if not fname.lower().endswith(".pdf"):
			return result

		try:
			from eu_einvoice.european_e_invoice.custom.sales_invoice import attach_xml_to_pdf
			result["fcontent"] = attach_xml_to_pdf(name, result["fcontent"])
		except ImportError:
			frappe.log_error(
				"E-Invoice embed requested but eu_einvoice is not installed",
				"ChannelAwareNotification E-Invoice",
			)
		except Exception as e:
			frappe.log_error(
				f"E-Invoice PDF embed for {name} failed: {e}",
				"ChannelAwareNotification E-Invoice",
			)
		return result

	return wrapped
