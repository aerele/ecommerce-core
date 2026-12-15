from collections import defaultdict, deque

import erpnext
import frappe
from erpnext.setup.utils import get_exchange_rate
from frappe import _
from frappe.utils import flt

DUMMY_TAX_CATEGORY = "Ecommerce Integrations - Ignore"

# Internal per-tax-row carrier for {item_code: [rate, amount]}.
ITEM_WISE_TAX_KEY = "_item_wise_tax"


def get_dummy_tax_category() -> str:
	"""Get a dummy tax category used for ignoring tax templates.

	This is used for ensuring that no tax templates are applied on transaction."""

	if not frappe.db.exists("Tax Category", DUMMY_TAX_CATEGORY):
		frappe.get_doc(doctype="Tax Category", title=DUMMY_TAX_CATEGORY).insert()
	return DUMMY_TAX_CATEGORY


def set_item_wise_tax_details(doc):
	"""Seed `_item_wise_tax_details` for our dont_recompute rows (ERPNext v15+ won't build it)."""

	if not doc.meta.get_field("item_wise_tax_details"):
		return

	items_by_code = defaultdict(list)
	for item in doc.get("items"):
		items_by_code[item.item_code].append(item)

	# ERPNext checks the breakup against the tax row in company currency
	conversion_rate = _get_conversion_rate(doc)

	rows = []
	for tax in doc.get("taxes"):
		precision = tax.precision("base_tax_amount")
		for item_code, (rate, amount) in (tax.get(ITEM_WISE_TAX_KEY) or {}).items():
			# Unicommerce splits a qty>1 line into one row per unit; spread the tax across them.
			items = items_by_code.get(item_code) or []
			if not items:
				continue
			base_amount = flt(flt(amount) * conversion_rate, precision)
			for item, share in zip(items, _split_amount(base_amount, len(items), precision), strict=True):
				rows.append(
					frappe._dict(
						item=item,
						tax=tax,
						rate=flt(rate),
						amount=share,
						# replaced by the final net amount once totals are calculated
						taxable_amount=flt(_get_net_amount(item) * conversion_rate, precision),
					)
				)

	if rows:
		doc._item_wise_tax_details = rows
		doc.flags.ecommerce_item_wise_tax = True


def _get_conversion_rate(doc) -> float:
	"""The doc's exchange rate, fetched the way ERPNext does when the doc is not yet saved."""

	if doc.get("conversion_rate"):
		return flt(doc.conversion_rate)

	if not doc.get("currency"):
		return 1.0

	company_currency = erpnext.get_company_currency(doc.company)
	if doc.currency == company_currency:
		return 1.0

	# ERPNext keeps a rate that is already set, so the doc is saved with this same rate
	doc.conversion_rate = get_exchange_rate(
		doc.currency,
		company_currency,
		doc.get("posting_date") or doc.get("transaction_date"),
		"for_selling",
	)
	return flt(doc.conversion_rate)


def _get_net_amount(item) -> float:
	"""Value of a line; totals are unset before the doc is saved."""

	if item.get("net_amount") is not None:
		return flt(item.net_amount)
	return flt(item.qty) * flt(item.rate)


def refresh_item_wise_taxable_amounts(doc, method=None):
	"""Set our breakup rows' taxable value from the line's final net amount, after discounts.

	Runs on validate, after ERPNext has calculated the totals, and only for docs whose
	breakup we built: other apps' rows on dont_recompute taxes (e.g. a POS merge) are left alone.
	"""

	if not doc.flags.ecommerce_item_wise_tax:
		return

	for row in doc.get("_item_wise_tax_details") or []:
		if not row.tax.get("dont_recompute_tax"):
			continue
		multiplier = -1 if row.tax.get("add_deduct_tax") == "Deduct" else 1
		row.taxable_amount = flt(row.item.base_net_amount) * multiplier


def _split_amount(amount, count, precision=2):
	"""Split amount into count shares in the currency's smallest unit.

	The leftover units go one each to the first shares, so the shares add up to the
	amount exactly and none has the opposite sign of the amount.
	"""

	if count <= 1:
		return [amount]

	scale = 10**precision
	units = round(flt(amount) * scale)
	sign = -1 if units < 0 else 1
	share, leftover = divmod(abs(units), count)
	return [sign * (share + (1 if index < leftover else 0)) / scale for index in range(count)]


def copy_item_wise_tax_details(target, source_name, source_doctype="Sales Order"):
	"""Rebuild item-wise tax on a doc mapped from another transaction (SI/DN/credit note); mappers drop it."""

	if not target.meta.get_field("item_wise_tax_details"):
		return

	source = frappe.get_doc(source_doctype, source_name)

	# the target item mapped from each source row, via the link field its mapper set
	item_by_source_row = {}
	for item in target.get("items"):
		source_row = item.get("sales_invoice_item") or item.get("si_detail") or item.get("so_detail")
		if source_row:
			item_by_source_row[source_row] = item

	# one entry per source row: an item billed on several rows keeps each row's tax
	breakup_by_tax_row = defaultdict(list)
	for row in source.get("item_wise_tax_details") or []:
		item = item_by_source_row.get(row.item_row)
		if item:
			breakup_by_tax_row[row.tax_row].append((item, row))

	if not breakup_by_tax_row:
		return

	# queue each account's source rows in order; the k-th target row of an
	# account pairs with the k-th source row, so a source row with no items
	# keeps its place in line
	source_tax_rows = {row.tax_row for row in source.get("item_wise_tax_details") or []}
	source_details = defaultdict(deque)
	for tax in source.taxes:
		if tax.name in source_tax_rows:
			source_details[tax.account_head].append((tax, breakup_by_tax_row.get(tax.name, [])))

	source_breakup_total = defaultdict(float)
	for row in source.get("item_wise_tax_details") or []:
		source_breakup_total[row.tax_row] += flt(row.amount)

	source_qty_by_row = {item.name: flt(item.qty) for item in source.get("items") or []}

	rows = []
	for tax in target.get("taxes"):
		queue = source_details.get(tax.account_head)
		if not queue:
			continue
		source_tax, breakup = queue.popleft()
		tax_rows = []
		for item, row in breakup:
			# a mapped row can carry fewer units than its source row (partial
			# shipment or return), or negative ones (a credit note): its tax and
			# taxable value both follow the quantity
			source_qty = source_qty_by_row.get(row.item_row)
			target_qty = item.get("qty")
			quantity_ratio = flt(target_qty) / source_qty if source_qty and target_qty is not None else 1.0
			tax_rows.append(
				frappe._dict(
					item=item,
					tax=tax,
					rate=row.rate,
					amount=flt(row.amount) * quantity_ratio,
					taxable_amount=flt(row.taxable_amount) * quantity_ratio,
				)
			)

		_scale_actual_tax(tax, source_tax, tax_rows, source_breakup_total[source_tax.name])
		rows.extend(tax_rows)

	if rows:
		target._item_wise_tax_details = rows
		target.flags.ecommerce_item_wise_tax = True


def _scale_actual_tax(tax, source_tax, tax_rows, source_breakup_total):
	"""Scale a fixed-amount tax row by the share of its breakup the target carries.

	ERPNext copies an Actual tax row's full amount, so a partial delivery or return would
	keep the whole order's tax while its breakup holds only the mapped units' share, and
	the save would fail on the mismatch. Other charge types are recalculated by ERPNext.
	"""

	if tax.charge_type != "Actual" or not source_breakup_total:
		return

	ratio = sum(row.amount for row in tax_rows) / source_breakup_total
	tax.tax_amount = flt(flt(source_tax.tax_amount) * ratio, tax.precision("tax_amount"))


def validate_tax_template(doc, method=None):
	"""Prevent users from using dummy tax category for any item tax templates"""
	item = doc

	for d in item.get("taxes", []):
		if d.get("tax_category") == DUMMY_TAX_CATEGORY:
			frappe.throw(
				_("Tax category: '{}' can not be used in any tax templates.").format(DUMMY_TAX_CATEGORY)
			)
