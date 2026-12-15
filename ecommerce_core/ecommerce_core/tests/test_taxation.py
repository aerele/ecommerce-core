import unittest
from unittest.mock import MagicMock, patch

import frappe
from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, flt, nowdate

from ecommerce_core.utils.taxation import (
	ITEM_WISE_TAX_KEY,
	_split_amount,
	copy_item_wise_tax_details,
	set_item_wise_tax_details,
)


def _get_company():
	return frappe.db.get_value(
		"Company", {}, ["name", "default_currency"], as_dict=True, order_by="creation asc"
	)


def _get_tax_account(company):
	account = frappe.db.get_value("Account", {"company": company, "account_type": "Tax", "is_group": 0})
	if not account:
		raise unittest.SkipTest(f"no Tax account in company {company}")
	return account


def _make_item(item_code):
	if not frappe.db.exists("Item", item_code):
		item = frappe.new_doc("Item")
		item.update(
			{
				"item_code": item_code,
				"item_group": frappe.db.get_value("Item Group", {"is_group": 0}),
				"stock_uom": "Nos",
				"is_stock_item": 0,
			}
		)
		if item.meta.has_field("gst_hsn_code"):
			# India Compliance requires an HSN code on every item
			item.gst_hsn_code = frappe.db.get_value("GST HSN Code", {})
		item.insert(ignore_permissions=True)
	return item_code


def _make_customer():
	name = "_Test Ecommerce Tax Customer"
	if not frappe.db.exists("Customer", name):
		frappe.get_doc(doctype="Customer", customer_name=name).insert(ignore_permissions=True)
	return name


def _make_sales_order(company, items, tax_amount, item_wise_tax, **fields):
	"""An order with one Actual GST row carrying the per-item breakup, as the integrations build it."""

	so = frappe.get_doc(
		{
			"doctype": "Sales Order",
			"company": company.name,
			"customer": _make_customer(),
			"transaction_date": nowdate(),
			"delivery_date": add_days(nowdate(), 1),
			"ignore_pricing_rule": 1,
			"items": [{"item_code": _make_item(code), "qty": qty, "rate": rate} for code, qty, rate in items],
			"taxes": [
				{
					"charge_type": "Actual",
					"account_head": _get_tax_account(company.name),
					"description": "GST",
					"tax_amount": tax_amount,
					"dont_recompute_tax": 1,
					ITEM_WISE_TAX_KEY: item_wise_tax,
				}
			],
			**fields,
		}
	)
	set_item_wise_tax_details(so)
	so.insert(ignore_permissions=True)
	return so


def _saved_breakup(doc):
	"""{item_row: (amount, taxable_amount)} as stored in the Item Wise Tax Detail table"""

	return {
		row.item_row: (flt(row.amount), flt(row.taxable_amount))
		for row in frappe.get_all(
			"Item Wise Tax Detail",
			filters={"parent": doc.name, "parenttype": doc.doctype},
			fields=["item_row", "amount", "taxable_amount"],
		)
	}


class TestItemWiseTaxOnSavedDocuments(IntegrationTestCase):
	"""Save real documents, so ERPNext's own check of the breakup against the tax row runs."""

	def setUp(self):
		if not frappe.get_meta("Sales Order").get_field("item_wise_tax_details"):
			self.skipTest("ERPNext without item_wise_tax_details table")
		self.company = _get_company()

	def test_foreign_currency_breakup_is_stored_in_company_currency(self):
		"""At an exchange rate of 2, 18 of tax is 36 in company currency on both the tax row and its breakup.

		Regression test: the breakup kept the order's currency, so ERPNext compared 18 with 36 and
		refused the save.
		"""
		currency = "USD" if self.company.default_currency != "USD" else "EUR"
		so = _make_sales_order(
			self.company,
			[("ECOM-TAX-A", 1, 100), ("ECOM-TAX-B", 1, 100)],
			tax_amount=18,
			item_wise_tax={"ECOM-TAX-A": [9, 9], "ECOM-TAX-B": [9, 9]},
			currency=currency,
			conversion_rate=2,
		)

		breakup = _saved_breakup(so)
		self.assertEqual(so.taxes[0].base_tax_amount_after_discount_amount, 36)
		self.assertEqual(breakup, {item.name: (18, 200) for item in so.items})

	def test_taxable_value_is_the_net_amount_after_discount(self):
		"""An order-level discount lowers each line's taxable value; a fully discounted line's is 0.

		Regression test: the taxable value was qty x rate, which ignores the discount, and a 0 net
		amount fell back to it as well.
		"""
		so = _make_sales_order(
			self.company,
			[("ECOM-TAX-A", 1, 100), ("ECOM-TAX-B", 1, 0)],
			tax_amount=9,
			item_wise_tax={"ECOM-TAX-A": [18, 9], "ECOM-TAX-B": [0, 0]},
			apply_discount_on="Net Total",
			discount_amount=50,
		)

		by_code = {item.item_code: item.name for item in so.items}
		breakup = _saved_breakup(so)
		self.assertEqual(breakup[by_code["ECOM-TAX-A"]], (9, 50))
		self.assertEqual(breakup[by_code["ECOM-TAX-B"]], (0, 0))

	def test_partial_delivery_scales_the_actual_tax_row(self):
		"""Delivering 1 of 2 units carries half the tax on both the breakup and the tax row.

		Regression test: the breakup was halved but the Actual tax row kept the order's full
		tax, so ERPNext refused to save the Delivery Note.
		"""
		so = _make_sales_order(
			self.company,
			[("ECOM-TAX-A", 2, 100)],
			tax_amount=36,
			item_wise_tax={"ECOM-TAX-A": [18, 36]},
		)
		so.submit()

		dn = make_delivery_note(so.name)
		dn.items[0].qty = 1
		copy_item_wise_tax_details(dn, so.name)
		dn.insert(ignore_permissions=True)

		self.assertEqual(dn.taxes[0].tax_amount, 18)
		self.assertEqual(_saved_breakup(dn), {dn.items[0].name: (18, 100)})


class TestSplitAmount(unittest.TestCase):
	def test_split_keeps_every_share_on_the_amounts_side_of_zero(self):
		"""Regression test: 0.06 over 10 rows gave nine rows 0.01 and the last -0.03."""
		for amount in (0.06, -0.06):
			shares = _split_amount(amount, 10)
			self.assertAlmostEqual(sum(shares), amount)
			self.assertTrue(all(share * amount >= 0 for share in shares), shares)

	def test_split_spreads_the_leftover_one_unit_at_a_time(self):
		self.assertEqual(_split_amount(10, 3), [3.34, 3.33, 3.33])
		self.assertEqual(_split_amount(10, 3, precision=0), [4, 3, 3])


class TestSetItemWiseTaxDetails(IntegrationTestCase):
	def test_set_item_wise_tax_details_builds_item_wise_details(self):
		# dont_recompute rows must seed the item-wise breakup, else IC rejects the order.
		if not frappe.get_meta("Sales Order").get_field("item_wise_tax_details"):
			self.skipTest("ERPNext without item_wise_tax_details table")

		so = frappe.new_doc("Sales Order")
		so.company = _get_company().name
		so.append("items", {"item_code": "ECOM-A", "qty": 1, "rate": 100})
		so.append("items", {"item_code": "ECOM-B", "qty": 2, "rate": 50})
		so.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "CGST",
				"tax_amount": 18,
				"dont_recompute_tax": 1,
				ITEM_WISE_TAX_KEY: {"ECOM-A": [9, 9], "ECOM-B": [9, 9]},
			},
		)

		set_item_wise_tax_details(so)

		rows = so.get("_item_wise_tax_details")
		self.assertEqual(len(rows), 2)
		by_item = {row.item.item_code: row for row in rows}
		self.assertEqual(by_item["ECOM-A"].rate, 9)
		self.assertEqual(by_item["ECOM-A"].amount, 9)
		self.assertEqual(by_item["ECOM-A"].taxable_amount, 100)
		self.assertEqual(by_item["ECOM-B"].taxable_amount, 100)

	def test_set_item_wise_tax_details_skips_rows_without_item_wise_tax(self):
		# Rows without per-item data (e.g. shipping without an item) produce no rows.
		if not frappe.get_meta("Sales Order").get_field("item_wise_tax_details"):
			self.skipTest("ERPNext without item_wise_tax_details table")

		so = frappe.new_doc("Sales Order")
		so.company = _get_company().name
		so.append("items", {"item_code": "ECOM-A", "qty": 1, "rate": 100})
		so.append(
			"taxes",
			{"charge_type": "Actual", "account_head": "Shipping", "tax_amount": 50, "dont_recompute_tax": 1},
		)

		set_item_wise_tax_details(so)

		self.assertFalse(so.get("_item_wise_tax_details"))

	def test_untaxed_items_in_mixed_order_get_nil_rated(self):
		# Mixed order: items with no GST must be flagged Nil-Rated, else IC blocks the order.
		if not frappe.get_meta("Item Tax Template").has_field("gst_treatment"):
			self.skipTest("India Compliance not installed")
		template = frappe.db.get_value("Item Tax Template", {"gst_treatment": "Nil-Rated"}, "name")
		if not template:
			self.skipTest("India Compliance Nil-Rated template not available")

		so = frappe.new_doc("Sales Order")
		so.company = frappe.db.get_value("Item Tax Template", template, "company")
		so.append("items", {"item_code": "ECOM-TAX", "qty": 1, "rate": 100})
		so.append("items", {"item_code": "ECOM-ZERO", "qty": 1, "rate": 100})
		so.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "CGST",
				"tax_amount": 9,
				"dont_recompute_tax": 1,
				# ECOM-ZERO carries an explicit [0, 0] row: still untaxed.
				ITEM_WISE_TAX_KEY: {"ECOM-TAX": [9, 9], "ECOM-ZERO": [0, 0]},
			},
		)

		set_item_wise_tax_details(so)

		by_item = {item.item_code: item for item in so.items}
		self.assertFalse(by_item["ECOM-TAX"].item_tax_template)
		self.assertEqual(by_item["ECOM-ZERO"].item_tax_template, template)

	def test_untaxed_item_gets_its_item_masters_zero_tax_template(self):
		"""An item set up as Exempted keeps that treatment rather than becoming Nil-Rated."""
		if not frappe.get_meta("Item Tax Template").has_field("gst_treatment"):
			self.skipTest("India Compliance not installed")
		exempted = frappe.db.get_value(
			"Item Tax Template", {"gst_treatment": "Exempted", "disabled": 0}, "name"
		)
		if not exempted:
			self.skipTest("India Compliance Exempted template not available")

		company = frappe.db.get_value("Item Tax Template", exempted, "company")
		item_code = _make_item("ECOM-EXEMPT")
		frappe.get_doc("Item", item_code).append("taxes", {"item_tax_template": exempted}).db_insert()

		so = frappe.new_doc("Sales Order")
		so.company = company
		so.append("items", {"item_code": "ECOM-TAX", "qty": 1, "rate": 100})
		so.append("items", {"item_code": item_code, "qty": 1, "rate": 100})
		so.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "CGST",
				"tax_amount": 9,
				"dont_recompute_tax": 1,
				ITEM_WISE_TAX_KEY: {"ECOM-TAX": [9, 9]},
			},
		)

		set_item_wise_tax_details(so)

		self.assertEqual(so.items[1].item_tax_template, exempted)


class TestCopyItemWiseTaxDetails(unittest.TestCase):
	"""A doc mapped from another transaction keeps each tax row's own breakup."""

	@staticmethod
	def _source():
		"""One tax row per line item, all on the same account (Shopify without tax consolidation)."""
		return frappe._dict(
			taxes=[
				frappe._dict(name="T1", account_head="GST - TC"),
				frappe._dict(name="T2", account_head="GST - TC"),
			],
			item_wise_tax_details=[
				frappe._dict(tax_row="T1", item_row="SOI-A", rate=18.0, amount=18.0, taxable_amount=100.0),
				frappe._dict(tax_row="T2", item_row="SOI-B", rate=18.0, amount=36.0, taxable_amount=200.0),
			],
		)

	@staticmethod
	def _target(items):
		tax_rows = [
			frappe._dict(name="DT1", account_head="GST - TC"),
			frappe._dict(name="DT2", account_head="GST - TC"),
		]
		target = MagicMock()
		target.get.side_effect = {"items": items, "taxes": tax_rows}.get
		return target, tax_rows

	def test_copies_each_rows_breakup_to_its_own_tax_row(self):
		target, (tax_a, tax_b) = self._target(
			[frappe._dict(so_detail="SOI-A"), frappe._dict(so_detail="SOI-B")]
		)

		with patch("frappe.get_doc", return_value=self._source()):
			copy_item_wise_tax_details(target, "SO-1")

		rows = target._item_wise_tax_details
		self.assertEqual([row.tax for row in rows], [tax_a, tax_b])
		self.assertAlmostEqual(rows[0].amount, 18.0)
		self.assertAlmostEqual(rows[1].amount, 36.0)

	def test_row_of_an_absent_item_keeps_its_queue_slot(self):
		"""Shipping only item B must not move B's breakup onto item A's tax row."""
		target, (_tax_a, tax_b) = self._target([frappe._dict(so_detail="SOI-B")])

		with patch("frappe.get_doc", return_value=self._source()):
			copy_item_wise_tax_details(target, "SO-1")

		rows = target._item_wise_tax_details
		self.assertEqual(len(rows), 1)
		self.assertIs(rows[0].tax, tax_b)
		self.assertAlmostEqual(rows[0].amount, 36.0)

	def test_partially_shipped_row_scales_tax_and_taxable_amount(self):
		"""A partly fulfilled row records only its own units' tax and taxable value.

		Regression test: the source row's full tax and taxable amount were copied
		even when fewer units were shipped, so the breakup overstated both and
		broke rate x taxable_amount = amount.
		"""
		source = frappe._dict(
			taxes=[frappe._dict(name="T1", account_head="GST - TC")],
			items=[frappe._dict(name="SOI-A", qty=2)],
			item_wise_tax_details=[
				frappe._dict(tax_row="T1", item_row="SOI-A", rate=18.0, amount=36.0, taxable_amount=200.0)
			],
		)
		target, (tax_a, _) = self._target([frappe._dict(so_detail="SOI-A", qty=1)])

		with patch("frappe.get_doc", return_value=source):
			copy_item_wise_tax_details(target, "SO-1")

		row = target._item_wise_tax_details[0]
		self.assertIs(row.tax, tax_a)
		self.assertAlmostEqual(row.taxable_amount, 100.0)
		self.assertAlmostEqual(row.amount, 18.0)

	def test_returned_row_negates_tax_and_taxable_amount(self):
		"""A return maps negative quantities: both breakup values carry the sign.

		Regression test: the taxable value turned negative on credit notes while
		the tax amount stayed positive, misstating the return's tax breakup.
		"""
		source = frappe._dict(
			taxes=[frappe._dict(name="T1", account_head="GST - TC")],
			items=[frappe._dict(name="SOI-A", qty=1)],
			item_wise_tax_details=[
				frappe._dict(tax_row="T1", item_row="SOI-A", rate=18.0, amount=18.0, taxable_amount=100.0)
			],
		)
		target, (tax_a, _) = self._target([frappe._dict(so_detail="SOI-A", qty=-1)])

		with patch("frappe.get_doc", return_value=source):
			copy_item_wise_tax_details(target, "SO-1")

		row = target._item_wise_tax_details[0]
		self.assertIs(row.tax, tax_a)
		self.assertAlmostEqual(row.taxable_amount, -100.0)
		self.assertAlmostEqual(row.amount, -18.0)
