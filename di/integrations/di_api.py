"""FBR Digital Invoicing API integration (PRAL DI API v1.12).

Handles both postinvoicedata and validateinvoicedata endpoints.
"""

import json
from dataclasses import asdict, dataclass
from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe import _
from frappe.utils import flt, now

from di.constants import (
	DI_BASE_URL,
	DI_POST_PROD,
	DI_POST_SANDBOX,
	DI_VALIDATE_PROD,
	DI_VALIDATE_SANDBOX,
	INVOICE_TYPE_DEBIT_NOTE,
	INVOICE_TYPE_SALE,
)
from di.digital_invoicing.doctype.di_log.di_log import create_log


@dataclass
class Invoice:
	invoiceType: str
	invoiceDate: str
	sellerBusinessName: str
	sellerNTNCNIC: str
	sellerProvince: str
	sellerAddress: str
	buyerNTNCNIC: str
	buyerBusinessName: str
	buyerRegistrationType: str
	buyerProvince: str
	buyerAddress: str
	invoiceRefNo: str
	items: list


@dataclass
class InvoiceItem:
	discount: float
	fedPayable: float
	furtherTax: float
	hsCode: str
	extraTax: float
	productDescription: str
	quantity: float
	rate: str
	salesTaxApplicable: float
	salesTaxWithheldAtSource: float
	sroItemSerialNo: str
	sroScheduleNo: str
	totalValues: float
	uoM: str
	valueSalesExcludingST: float
	saleType: str
	fixedNotifiedValueOrRetailPrice: float


def _as_decimal(value) -> Decimal:
	if value in (None, ""):
		return Decimal("0")
	return Decimal(str(value))


def _round_currency(value) -> float:
	return float(_as_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _format_rate(percentage, sale_type) -> str:
	if sale_type == "Exempt goods":
		return "Exempt"
	normalized = _as_decimal(percentage).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP).normalize()
	rate_text = format(normalized, "f").rstrip("0").rstrip(".")
	return f"{rate_text or '0'}%"


def _safe_str(value) -> str:
	return "" if value in (None, "") else str(value)


def post_invoice(doc, resync=False):
	"""Submit invoice to FBR DI API (postinvoicedata)."""
	settings = _get_settings(doc.company)
	if not settings:
		return
	if not resync and not settings.auto_post_on_submit:
		return

	payload = build_di_payload(doc)
	url = _get_post_url(settings)
	token = settings.get_password("access_token")

	if settings.sync_mode == "Sandbox" and doc.get("di_scenario_id"):
		payload["scenarioId"] = doc.di_scenario_id

	try:
		response = _make_request(url, payload, token)
	except Exception as e:
		create_log(
			doc.doctype,
			doc.name,
			payload,
			str(e),
			status="Error",
			api_type="DI Post",
			title=f"DI Post Error: {doc.doctype} {doc.name}",
		)
		frappe.throw(_("FBR DI API request failed: {0}").format(str(e)))

	invoice_number = response.get("invoiceNumber")
	if invoice_number:
		_handle_success(doc, payload, response, invoice_number, resync)
	else:
		_handle_error(doc, payload, response)


def validate_invoice(doc):
	"""Validate invoice with FBR without posting (validateinvoicedata)."""
	settings = _get_settings(doc.company)
	if not settings:
		frappe.throw(_("DI Settings not found for company {0}").format(doc.company))

	payload = build_di_payload(doc)
	url = _get_validate_url(settings)
	token = settings.get_password("access_token")

	if settings.sync_mode == "Sandbox" and doc.get("di_scenario_id"):
		payload["scenarioId"] = doc.di_scenario_id

	try:
		response = _make_request(url, payload, token)
	except Exception as e:
		create_log(
			doc.doctype,
			doc.name,
			payload,
			str(e),
			status="Error",
			api_type="DI Validate",
			title=f"DI Validate Error: {doc.doctype} {doc.name}",
		)
		frappe.throw(_("FBR DI validation request failed: {0}").format(str(e)))

	create_log(
		doc.doctype,
		doc.name,
		payload,
		response,
		status="Success" if _is_valid_response(response) else "Error",
		api_type="DI Validate",
		title=f"DI Validate: {doc.doctype} {doc.name}",
	)
	return response


def build_di_payload(doc):
	"""Build the DI API JSON payload from an ERPNext invoice document."""
	info = _get_configurations(
		doc.get("customer", default=None),
		doc.get("supplier", default=None),
		doc.company,
	)
	is_purchase = doc.doctype == "Purchase Invoice"

	invoice_type = INVOICE_TYPE_SALE
	invoice_ref_no = ""
	if doc.get("is_return") and doc.get("return_against"):
		invoice_type = INVOICE_TYPE_DEBIT_NOTE
		invoice_ref_no = frappe.db.get_value(doc.doctype, doc.return_against, "di_integration_id") or ""

	invoice = Invoice(
		invoiceType=invoice_type if not is_purchase else "Purchase Invoice",
		invoiceDate=(
			doc.posting_date.strftime("%Y-%m-%d")
			if hasattr(doc.posting_date, "strftime")
			else str(doc.posting_date)
		),
		sellerBusinessName=(
			info["supplier"]["business_name"] if is_purchase else info["company"]["business_name"]
		),
		sellerNTNCNIC=(info["supplier"]["ntncnic"] if is_purchase else info["company"]["ntncnic"]),
		sellerProvince=(info["supplier"]["province"] if is_purchase else info["company"]["province"]),
		sellerAddress=(info["supplier"]["address"] if is_purchase else info["company"]["address"]),
		buyerNTNCNIC=(info["customer"]["ntncnic"] if not is_purchase else info["company"]["ntncnic"]),
		buyerBusinessName=(
			info["customer"]["business_name"] if not is_purchase else info["company"]["business_name"]
		),
		buyerRegistrationType=(
			info["customer"].get("registration_type", "") if not is_purchase else "Registered"
		),
		buyerProvince=(info["customer"]["province"] if not is_purchase else info["company"]["province"]),
		buyerAddress=(info["customer"]["address"] if not is_purchase else info["company"]["address"]),
		invoiceRefNo=invoice_ref_no,
		items=_build_invoice_items(doc),
	)

	return asdict(invoice)


def _get_settings(company):
	from di.digital_invoicing.doctype.di_settings.di_settings import get_settings, is_enabled

	if not is_enabled(company):
		return None
	return get_settings(company)


def _get_post_url(settings):
	path = DI_POST_SANDBOX if settings.sync_mode == "Sandbox" else DI_POST_PROD
	return f"{DI_BASE_URL}{path}"


def _get_validate_url(settings):
	path = DI_VALIDATE_SANDBOX if settings.sync_mode == "Sandbox" else DI_VALIDATE_PROD
	return f"{DI_BASE_URL}{path}"


def _make_request(url, payload, token):
	import requests

	response = requests.post(
		url,
		json=payload,
		headers={
			"Authorization": f"Bearer {token}",
			"Content-Type": "application/json",
			"Accept": "application/json",
		},
		timeout=30,
	)
	if response.status_code == 401:
		frappe.throw(_("FBR API returned 401 Unauthorized. Check your access token."))
	if response.status_code == 500:
		frappe.throw(_("FBR API returned 500 Internal Server Error. Contact FBR administrator."))
	try:
		return response.json()
	except requests.exceptions.JSONDecodeError:
		import json
		import re

		# FBR API sometimes returns JSON with trailing commas
		text = re.sub(r",\s*([}\]])", r"\1", response.text)
		return json.loads(text)


def _is_valid_response(response):
	vr = response.get("validationResponse", {})
	return vr.get("statusCode") == "00" and vr.get("status", "").lower() == "valid"


def _handle_success(doc, payload, response, invoice_number, resync):
	dated = response.get("dated", now())

	if resync:
		doc.db_set("di_integration_id", invoice_number, update_modified=False)
		doc.db_set("is_di_posted", 1, update_modified=False)
		doc.db_set("di_posting_datetime", dated, update_modified=False)
	else:
		doc.di_integration_id = invoice_number
		doc.is_di_posted = 1
		doc.di_posting_datetime = dated

	create_log(
		doc.doctype,
		doc.name,
		payload,
		response,
		status="Success",
		api_type="DI Post",
		title=f"DI Post Success: {doc.doctype} {doc.name}",
		fbr_invoice_number=invoice_number,
	)


def _handle_error(doc, payload, response):
	error_parts = []
	vr = response.get("validationResponse", {})

	if vr.get("error"):
		error_parts.append(vr["error"])

	for item_status in vr.get("invoiceStatuses") or []:
		if item_status.get("status") != "Valid" and item_status.get("error"):
			error_parts.append(f"Item {item_status.get('itemSNo', '?')}: {item_status['error']}")

	error_msg = "\n".join(error_parts) if error_parts else str(response)

	create_log(
		doc.doctype,
		doc.name,
		payload,
		response,
		status="Error",
		api_type="DI Post",
		title=f"DI Post Error: {doc.doctype} {doc.name}",
		error_code=vr.get("errorCode", ""),
		error_message=error_msg,
	)
	frappe.throw(_("Digital Invoicing Error:\n{0}").format(error_msg))


def _get_configurations(customer, supplier, company):
	customer_doc = frappe.get_doc("Customer", customer) if customer else None
	supplier_doc = frappe.get_doc("Supplier", supplier) if supplier else None

	settings = None
	if frappe.db.exists("DI Settings", {"company": company}):
		settings = frappe.get_doc("DI Settings", company)

	company_doc = frappe.get_doc("Company", company)

	return {
		"customer": {
			"ntncnic": _safe_str(customer_doc.get("ntn_cnic")) if customer_doc else "",
			"business_name": _safe_str(customer_doc.get("customer_name")) if customer_doc else "",
			"registration_type": _safe_str(customer_doc.get("registration_type")) if customer_doc else "",
			"province": _safe_str(customer_doc.get("province")) if customer_doc else "",
			"address": _safe_str(customer_doc.get("di_address")) if customer_doc else "",
		}
		if customer_doc
		else {"ntncnic": "", "business_name": "", "registration_type": "", "province": "", "address": ""},
		"supplier": {
			"ntncnic": _safe_str(supplier_doc.get("tax_id")) if supplier_doc else "",
			"business_name": _safe_str(supplier_doc.get("supplier_name")) if supplier_doc else "",
			"registration_type": _safe_str(supplier_doc.get("registration_type")) if supplier_doc else "",
			"province": _safe_str(supplier_doc.get("province")) if supplier_doc else "",
			"address": _safe_str(supplier_doc.get("di_address")) if supplier_doc else "",
		}
		if supplier_doc
		else {"ntncnic": "", "business_name": "", "registration_type": "", "province": "", "address": ""},
		"company": {
			"ntncnic": _safe_str(settings.ntn_cnic if settings else company_doc.get("tax_id")),
			"business_name": _safe_str(company_doc.get("company_name")),
			"province": _safe_str(settings.province if settings else ""),
			"address": _safe_str(settings.address if settings else ""),
		},
	}


def _get_taxes(doc):
	"""Organize tax data keyed by item row (idx) and di_tax_type.

	ERPNext 16 keeps the tax of each item row in the "Item Wise Tax Detail" child
	table instead of the JSON field "item_wise_tax_detail" on the tax row. That table
	is only filled in on_update, so before_submit has to read the rows that
	calculate_taxes_and_totals keeps on the document.
	"""
	itemised_tax = {}

	for item_idx, tax_type, rate, amount in _iter_item_wise_taxes(doc):
		if not item_idx or not tax_type:
			continue

		tax = itemised_tax.setdefault(item_idx, {}).setdefault(tax_type, {"percentage": 0.0, "amount": 0.0})
		tax["percentage"] += flt(rate)
		tax["amount"] += flt(amount)

	return itemised_tax


def _iter_item_wise_taxes(doc):
	"""Yield (item idx, di_tax_type, rate, amount in company currency)."""
	calculated = doc.get("_item_wise_tax_details")
	if calculated:
		for row in calculated:
			yield row.item.get("idx"), row.tax.get("di_tax_type"), row.rate, row.amount
		return

	item_idx = {item.name: item.idx for item in doc.items}
	tax_types = {tax.name: tax.get("di_tax_type") for tax in doc.taxes}
	for row in doc.get("item_wise_tax_details") or []:
		yield item_idx.get(row.item_row), tax_types.get(row.tax_row), row.rate, row.amount


def _build_invoice_items(doc):
	"""Transform invoice line items to FBR DI format."""
	item_taxes = _get_taxes(doc)
	invoice_items = []
	conversion_rate = _as_decimal(doc.get("conversion_rate") or 1)

	for line in doc.items:
		tax_data = item_taxes.get(line.get("idx"), {})
		gst = tax_data.get("Sales Tax", {"percentage": 0.0, "amount": 0.0})
		further_tax = tax_data.get("Further Tax", {"percentage": 0.0, "amount": 0.0})
		extra_tax = tax_data.get("Extra Tax", {"percentage": 0.0, "amount": 0.0})

		qty = flt(line.get("qty", 0))
		value_excl_st = _round_currency(line.get("base_net_amount") or line.get("net_amount", 0))

		sales_tax = _round_currency(
			_as_decimal(value_excl_st) * _as_decimal(gst["percentage"]) / Decimal("100")
		)
		further_tax_amt = _round_currency(further_tax["amount"])
		extra_tax_amt = _round_currency(extra_tax["amount"])

		qty_decimal = _as_decimal(qty)
		fixed_price = _round_currency(line.get("base_price_list_rate") or 0)
		if not fixed_price:
			fixed_price = _round_currency(_as_decimal(value_excl_st) / qty_decimal) if qty_decimal else 0.0

		discount = _as_decimal(line.get("discount_amount", 0)) * qty_decimal * conversion_rate

		total_values = _round_currency(
			_as_decimal(value_excl_st)
			+ _as_decimal(sales_tax)
			+ _as_decimal(further_tax_amt)
			+ _as_decimal(extra_tax_amt)
		)

		sale_type = line.get("di_sale_type") or ""

		product_description = _safe_str(line.get("item_name", ""))
		row_no = line.get("idx")
		if row_no:
			product_description = f"{product_description} (Row {row_no})".strip()

		invoice_item = InvoiceItem(
			discount=max(_round_currency(discount), 0.0),
			fedPayable=_round_currency(_as_decimal(line.get("di_fed_payable", 0)) * conversion_rate),
			furtherTax=further_tax_amt,
			hsCode=_safe_str(line.get("di_hs_code", "")),
			extraTax=extra_tax_amt,
			productDescription=product_description,
			quantity=round(qty, 4),
			rate=_format_rate(gst["percentage"], sale_type),
			salesTaxApplicable=sales_tax,
			salesTaxWithheldAtSource=0.0,
			sroItemSerialNo=_safe_str(line.get("di_sro_serial_no", "")),
			sroScheduleNo=_safe_str(line.get("di_schedule_no", "")),
			totalValues=total_values,
			uoM=_safe_str(line.get("di_hs_uom", "")),
			valueSalesExcludingST=value_excl_st,
			saleType=sale_type,
			fixedNotifiedValueOrRetailPrice=fixed_price,
		)

		invoice_items.append(asdict(invoice_item))

	return invoice_items
