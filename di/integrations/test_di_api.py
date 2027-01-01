# Copyright (c) 2026, kodlyft and Contributors
# See license.txt

import frappe
from frappe.tests import UnitTestCase

from di.integrations.di_api import _build_invoice_items

# (item, tax, rate, amount)
ROWS = [(0, 0, 18, 180), (1, 0, 18, 90), (0, 1, 4, 40), (1, 1, 4, 20), (0, 2, 1, 10)]


def _invoice():
	"""An unsaved invoice with the same item in two rows."""
	doc = frappe.new_doc("Sales Invoice")
	doc.conversion_rate = 1
	for name, amount in (("item-1", 1000), ("item-2", 500)):
		row = doc.append("items", {"item_code": "A", "item_name": "A", "qty": 1, "base_net_amount": amount})
		row.name = name
	for name, tax_type in (("tax-1", "Sales Tax"), ("tax-2", "Further Tax"), ("tax-3", "")):
		row = doc.append("taxes", {"di_tax_type": tax_type})
		row.name = name
	return doc


class TestItemWiseTaxes(UnitTestCase):
	def assert_taxes(self, doc):
		items = _build_invoice_items(doc)
		self.assertEqual([i["rate"] for i in items], ["18%", "18%"])
		self.assertEqual([i["salesTaxApplicable"] for i in items], [180, 90])
		self.assertEqual([i["furtherTax"] for i in items], [40, 20])
		self.assertEqual([i["totalValues"] for i in items], [1220, 610])

	def test_saved_invoice(self):
		"""A saved invoice has its taxes in the Item Wise Tax Detail table."""
		doc = _invoice()
		for item, tax, rate, amount in ROWS:
			doc.append(
				"item_wise_tax_details",
				{
					"item_row": doc.items[item].name,
					"tax_row": doc.taxes[tax].name,
					"rate": rate,
					"amount": amount,
				},
			)
		self.assert_taxes(doc)

	def test_invoice_being_submitted(self):
		"""In before_submit that table is still empty."""
		doc = _invoice()
		doc._item_wise_tax_details = [
			frappe._dict(item=doc.items[item], tax=doc.taxes[tax], rate=rate, amount=amount)
			for item, tax, rate, amount in ROWS
		]
		self.assert_taxes(doc)

	def test_invoice_without_taxes(self):
		items = _build_invoice_items(_invoice())
		self.assertEqual([i["salesTaxApplicable"] for i in items], [0, 0])
