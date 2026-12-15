# Copyright (c) 2026, Aerele Technologies and contributors
# For license information, please see license.txt

"""Tests for the shared Ecommerce Dashboard API and query helpers."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ecommerce_core.dashboard import api, queries
from ecommerce_core.dashboard.adapter import DashboardAdapter
from ecommerce_core.dashboard.registry import Provider, Registry


class TestDashboardQueries(IntegrationTestCase):
	def test_like_pattern_escapes_wildcards(self):
		self.assertEqual(queries.like_pattern("50%_off"), "%50\\%\\_off%")

	def test_existing_fields_skip_unknown_columns(self):
		self.assertEqual(queries._existing_fields("Sales Order", [("no_such_field", "Label")]), [])
		self.assertIn(
			("customer_name", "Customer"),
			queries._existing_fields("Sales Order", [("customer_name", "Customer")]),
		)

	def test_row_details_carry_keys_and_drop_empty_values(self):
		order = frappe._dict(customer_name="Ravi", blank="")
		details = queries._row_details(order, [("customer_name", "Customer"), ("blank", "Blank")], None, [])
		self.assertEqual(details, [{"key": "customer_name", "label": "Customer", "value": "Ravi"}])

	def test_detail_facts_carry_keys_and_drop_empty_values(self):
		row = frappe._dict(customer_name="Ravi", blank="")
		facts = queries._detail_facts(row, [("customer_name", "Customer"), ("blank", "Blank")])
		self.assertEqual(facts, [{"key": "customer_name", "label": "Customer", "value": "Ravi"}])


class TestDashboardAPI(IntegrationTestCase):
	def test_parse_filters(self):
		self.assertIsNone(api._parse_filters(None))
		self.assertIsNone(api._parse_filters("not json"))
		self.assertEqual(api._parse_filters('{"channel": "CUSTOM"}'), {"channel": "CUSTOM"})
		self.assertIsNone(api._parse_filters('{"channel": ""}'))

	def test_get_summary_shape(self):
		summary = api.get_summary()
		self.assertIn("providers", summary)
		self.assertIn("problems", summary)
		for key in ("registered", "enabled", "mapped_items", "failed_syncs"):
			self.assertIn(key, summary["tiles"])

	def test_get_section_shapes(self):
		for section in ("orders", "payments", "items", "logs"):
			data = api.get_section(section)
			self.assertIsInstance(data["rows"], list)
			self.assertIsInstance(data["total"], int)

	def test_orders_section_declares_connector_columns_and_filters(self):
		data = api.get_section("orders")
		self.assertIn("columns", data)
		self.assertIn("filter_options", data)
		for column in data["columns"]:
			self.assertTrue(column.get("key"))
			self.assertTrue(column.get("label"))

	def test_unknown_section_is_rejected(self):
		with self.assertRaises(frappe.exceptions.ValidationError):
			api.get_section("no-such-section")

	def _mapping_provider(self, integration="acme", item_field="no_such_field"):
		from ecommerce_core.dashboard.adapter import DashboardAdapter
		from ecommerce_core.dashboard.registry import Provider

		class Mapping(DashboardAdapter):
			def is_enabled(self):
				return True

			def get_order_filter_options(self):
				return [{"key": "shop", "label": "Shop", "options": [("a", "a")]}]

			def get_filter_field_map(self):
				return {"shop": {"Sales Order": "customer_name", "Ecommerce Item": item_field}}

		provider = Provider(integration=integration, label="Acme", settings_doctype=None)
		provider.adapter = Mapping()
		provider.enabled = True
		return provider

	def test_filter_map_columns_skip_fields_the_doctype_lacks(self):
		provider = self._mapping_provider()
		self.assertEqual(
			api._filter_map_columns(provider, "Sales Order"),
			[{"key": "customer_name", "label": "Shop"}],
		)
		self.assertEqual(api._filter_map_columns(provider, "Ecommerce Item"), [])

	def test_summary_tile_filters_and_clause_follow_the_field_map(self):
		from ecommerce_core.dashboard.registry import Registry

		provider = self._mapping_provider(item_field="integration")
		registry = Registry(providers=[provider])

		self.assertEqual(api._summary_tile_filters(registry, "acme", '{"shop": "a"}'), {"shop": "a"})
		# Undeclared keys and the combined view carry no tile filters.
		self.assertIsNone(api._summary_tile_filters(registry, "acme", '{"other": "x"}'))
		self.assertIsNone(api._summary_tile_filters(registry, None, '{"shop": "a"}'))

		ecom = frappe.qb.DocType("Ecommerce Item")
		clause = api._tile_filter_clause(registry, "acme", {"shop": "a"}, "Ecommerce Item", ecom)
		self.assertIsNotNone(clause)
		# A doctype the map doesn't cover gets no clause.
		self.assertIsNone(
			api._tile_filter_clause(registry, "acme", {"shop": "a"}, "Item", frappe.qb.DocType("Item"))
		)

	def test_broken_warehouse_config_is_reported_not_hidden(self):
		from ecommerce_core.dashboard.registry import Provider, Registry

		broken = Provider(
			integration="brokenco",
			label="BrokenCo",
			settings_doctype="DocType That Does Not Exist",
		)
		registry = Registry(providers=[broken])

		# Unreadable settings: no warehouses are trusted (empty list, not all warehouses).
		self.assertEqual(api._warehouses(broken), [])
		problems = api._warehouse_problems(registry, None)
		self.assertTrue(any("BrokenCo" in problem for problem in problems))

		# A provider without settings still means all warehouses on purpose.
		plain = Provider(integration="plainco", label="PlainCo", settings_doctype=None)
		self.assertIsNone(api._warehouses(plain))

	def test_combined_view_keeps_only_filters_common_to_every_provider(self):
		from ecommerce_core.dashboard.registry import Provider

		unicommerce = Provider(integration="unicommerce", label="Unicommerce", settings_doctype=None)
		shopify = Provider(integration="shopify", label="Shopify", settings_doctype=None)
		channel_filter = [{"key": "channel", "label": "Channel", "options": [("CUSTOM", "CUSTOM")]}]

		declared = [(unicommerce, channel_filter)]
		# A provider that declares nothing makes nothing common in the combined view.
		self.assertEqual(api._common_filter_options(declared, ["unicommerce", "shopify"]), [])
		# A single-provider scope keeps that provider's own filters.
		options = api._common_filter_options(declared, ["unicommerce"])
		self.assertEqual([option["key"] for option in options], ["channel"])
		# When both declare the same key it stays common, with merged option values.
		declared = [
			(unicommerce, channel_filter),
			(shopify, [{"key": "channel", "label": "Channel", "options": [("WEB", "WEB")]}]),
		]
		options = api._common_filter_options(declared, ["unicommerce", "shopify"])
		self.assertEqual([option["key"] for option in options], ["channel"])
		self.assertEqual(options[0]["options"], [("CUSTOM", "CUSTOM"), ("WEB", "WEB")])

	def test_combined_view_keeps_only_columns_common_to_every_provider(self):
		from ecommerce_core.dashboard.registry import Provider

		unicommerce = Provider(integration="unicommerce", label="Unicommerce", settings_doctype=None)
		shopify = Provider(integration="shopify", label="Shopify", settings_doctype=None)
		uni_columns = [
			{"key": "channel", "label": "Channel"},
			{"key": "tracking", "label": "Tracking Number"},
		]

		declared = [(unicommerce, uni_columns)]
		# A provider that declares nothing leaves no common column in the combined view.
		self.assertEqual(api._common_order_columns(declared, ["unicommerce", "shopify"]), [])
		# A single-provider scope keeps that provider's own columns.
		self.assertEqual(
			[key["key"] for key in api._common_order_columns(declared, ["unicommerce"])],
			["channel", "tracking"],
		)
		# A key both providers declare stays common.
		declared = [
			(unicommerce, uni_columns),
			(shopify, [{"key": "channel", "label": "Channel"}]),
		]
		self.assertEqual(
			[key["key"] for key in api._common_order_columns(declared, ["unicommerce", "shopify"])],
			["channel"],
		)


MAPPED_WH = "_Test Dashboard Mapped WH"
OTHER_WH = "_Test Dashboard Other WH"


class _StockAdapter(DashboardAdapter):
	"""Connector stub whose warehouse configuration each test controls."""

	def __init__(self, warehouses=None, broken=False, field_map=None):
		self.warehouses = warehouses or []
		self.broken = broken
		self.field_map = field_map or {}
		self.pushed = []
		self.order_filter_calls = 0

	def is_enabled(self):
		return True

	def get_erpnext_warehouses(self):
		if self.broken:
			raise frappe.ValidationError("settings unreadable")
		return self.warehouses

	def push_inventory(self, ecommerce_items):
		self.pushed.extend(ecommerce_items)
		return "queued"

	def get_filter_field_map(self):
		return self.field_map

	def get_order_filter_options(self):
		self.order_filter_calls += 1
		return [{"key": key, "label": key.title(), "options": []} for key in self.field_map]


class TestDashboardItems(IntegrationTestCase):
	"""Items widget: warehouse scoping, push guard and SQL-side pagination."""

	def _provider(self, label, **adapter_kwargs) -> Provider:
		provider = Provider(
			integration=f"_dash_{frappe.generate_hash(length=8)}", label=label, settings_doctype=None
		)
		provider.adapter = _StockAdapter(**adapter_kwargs)
		provider.enabled = True
		return provider

	def _mapped_item(self, integration: str, stock: dict[str, float], sku: str | None = None) -> str:
		"""Insert an Item, its Ecommerce Item mapping and Bins; returns the Ecommerce Item name.

		Rows go in with db_insert so the test needs no Company, accounts or real
		Module Def for the made-up integration; only the dashboard queries read them.
		"""
		item_code = f"_DASH-{frappe.generate_hash(length=10)}"
		frappe.get_doc(
			doctype="Item",
			name=item_code,
			item_code=item_code,
			item_name=item_code,
			item_group="All Item Groups",
			stock_uom="Nos",
			is_stock_item=1,
		).db_insert()
		for warehouse, qty in stock.items():
			frappe.get_doc(
				doctype="Bin",
				name=frappe.generate_hash(length=10),
				item_code=item_code,
				warehouse=warehouse,
				actual_qty=qty,
				reserved_qty=0,
			).db_insert()
		ecommerce_item = frappe.get_doc(
			doctype="Ecommerce Item",
			name=frappe.generate_hash(length=10),
			integration=integration,
			erpnext_item_code=item_code,
			integration_item_code=item_code,
			sku=sku,
			has_variants=0,
		)
		ecommerce_item.db_insert()
		return ecommerce_item.name

	def _items_page(self, registry, integration, page, page_size=5, status=None):
		scope = [integration] if integration else [p.integration for p in registry.providers]
		# Keep the combined view to this test's integrations, not every mapping on the site.
		with patch.object(api, "_integrations_in_scope", return_value=scope):
			return api._items_section(registry, integration, None, status, page, page_size)

	def test_broken_warehouse_config_shows_no_stock_and_blocks_push(self):
		for case, kwargs in (
			("no warehouses configured", {"warehouses": []}),
			("settings cannot be read", {"broken": True}),
		):
			with self.subTest(case):
				provider = self._provider("BrokenCo", **kwargs)
				registry = Registry(providers=[provider])
				# The item has stock, just not in any warehouse this connector owns.
				name = self._mapped_item(provider.integration, {MAPPED_WH: 50, OTHER_WH: 70})

				self.assertEqual(api._warehouses(provider), [])
				problems = api._warehouse_problems(registry, provider.integration)
				self.assertTrue(any("BrokenCo" in p for p in problems), problems)

				for integration in (provider.integration, None):
					data = self._items_page(registry, integration, page=1)
					self.assertTrue(any("BrokenCo" in p for p in data["problems"]))
					row = next(r for r in data["rows"] if r["name"] == name)
					# Never the company-wide 120 presented as the connector's stock.
					self.assertEqual((row["actual"], row["available"]), (0, 0))
					self.assertEqual(row["stock_status"], "out")

				with patch.object(api, "load_registry", return_value=registry):
					with self.assertRaises(frappe.ValidationError):
						api.push_stock(name)
				self.assertEqual(provider.adapter.pushed, [])

	def test_configured_warehouses_scope_stock_and_allow_push(self):
		provider = self._provider("GoodCo", warehouses=[MAPPED_WH])
		registry = Registry(providers=[provider])
		name = self._mapped_item(provider.integration, {MAPPED_WH: 50, OTHER_WH: 70})

		self.assertEqual(api._warehouse_problems(registry, provider.integration), [])
		for integration in (provider.integration, None):
			row = next(
				r for r in self._items_page(registry, integration, page=1)["rows"] if r["name"] == name
			)
			# Only the mapped warehouse counts, not the other one.
			self.assertEqual(row["actual"], 50)
			self.assertEqual(row["stock_status"], "in")

		with patch.object(api, "load_registry", return_value=registry):
			self.assertEqual(api.push_stock(name), "queued")
		self.assertEqual(provider.adapter.pushed, [name])

	def test_item_counts_refresh_after_cache_invalidation(self):
		provider = self._provider("CacheCo", warehouses=[MAPPED_WH])
		self._mapped_item(provider.integration, {MAPPED_WH: 5})
		self.assertEqual(api._items_counts_sql(provider.integration, provider)["all"], 1)

		# A sync maps another item; the cached count is stale until the cache is invalidated.
		self._mapped_item(provider.integration, {MAPPED_WH: 0})
		self.assertEqual(api._items_counts_sql(provider.integration, provider)["all"], 1)

		queries.invalidate_dashboard_cache()
		counts = api._items_counts_sql(provider.integration, provider)
		self.assertEqual((counts["all"], counts["in"], counts["out"]), (2, 1, 1))

	def test_registered_name_matches_stored_module_def_spelling(self):
		# Connectors may register "shopify" while Link fields store the Module Def's "Shopify".
		provider = self._provider("CaseCo", warehouses=[MAPPED_WH])
		stored = provider.integration.upper()
		registry = Registry(providers=[provider])
		name = self._mapped_item(stored, {MAPPED_WH: 5, OTHER_WH: 70})

		self.assertIs(registry.get(stored), provider)
		with patch.object(frappe, "get_all", return_value=[stored]):
			frappe.local.ecommerce_scope_integrations = None
			try:
				scope = api._integrations_in_scope(registry, None)
			finally:
				frappe.local.ecommerce_scope_integrations = None
		self.assertEqual(scope, [provider.integration])  # one entry, not two

		data = self._items_page(registry, None, page=1)
		rows = [r for r in data["rows"] if r["name"] == name]
		self.assertEqual(len(rows), 1)  # listed once
		row = rows[0]
		# Resolved to the registered provider: its warehouses, label and push support.
		self.assertEqual((row["integration"], row["platform"]), (provider.integration, "CaseCo"))
		self.assertEqual(row["actual"], 5)
		self.assertTrue(row["can_push"])
		with patch.object(api, "load_registry", return_value=registry):
			self.assertEqual(api.push_stock(name), "queued")

	def test_item_filter_options_are_distinct_in_sql(self):
		provider = self._provider("SkuCo", field_map={"sku_key": {"Ecommerce Item": "sku"}})
		for sku in ("B", "A", "B", "A", "B"):
			self._mapped_item(provider.integration, {MAPPED_WH: 1}, sku=sku)

		original_sql = frappe.db.sql
		item_rows = []

		def spy(query, *args, **kwargs):
			result = original_sql(query, *args, **kwargs)
			if "`tabEcommerce Item`" in str(query):
				item_rows.append(len(result))
			return result

		with patch.object(frappe.db, "sql", side_effect=spy):
			options = api._item_filter_options(provider.integration, provider)

		self.assertEqual(
			options, [{"key": "sku_key", "label": "Sku_Key", "options": [("A", "A"), ("B", "B")]}]
		)
		self.assertEqual(max(item_rows), 2)

	def test_item_filter_options_skip_label_lookup_without_values(self):
		provider = self._provider("EmptyCo", field_map={"sku_key": {"Ecommerce Item": "sku"}})
		self.assertEqual(api._item_filter_options(provider.integration, provider), [])
		self.assertEqual(provider.adapter.order_filter_calls, 0)

	def test_summary_tile_filters_use_the_field_map_without_queries(self):
		provider = self._provider("ShopCo", field_map={"shop": {"Ecommerce Item": "sku"}})
		registry = Registry(providers=[provider])

		self.assertEqual(
			api._summary_tile_filters(registry, provider.integration, '{"shop": "a", "other": "x"}'),
			{"shop": "a"},
		)
		self.assertEqual(provider.adapter.order_filter_calls, 0)

	def test_summary_filters_skip_connectors_without_a_field_map(self):
		# Like Unicommerce: order filters, no field map.
		class OrdersOnly(_StockAdapter):
			def get_order_filter_options(self):
				self.order_filter_calls += 1
				return [{"key": "channel", "label": "Channel", "options": [("WEB", "WEB")]}]

			def get_pending_summary(self):
				return [{"currency": "INR", "amount": 100, "count": 1}]

		provider = self._provider("OrdersCo")
		provider.adapter = OrdersOnly()
		registry = Registry(providers=[provider])

		self.assertIsNone(api._summary_tile_filters(registry, provider.integration, '{"channel": "WEB"}'))
		with patch.object(api, "load_registry", return_value=registry):
			summary = api.get_summary(provider.integration, '{"channel": "WEB"}')
		self.assertFalse([p for p in summary["problems"] if "get_pending_summary" in p], summary["problems"])
		self.assertEqual(summary["tiles"]["pending"], [{"currency": "INR", "amount": 100, "count": 1}])

	def test_failed_bulk_sync_logs_count_as_failed(self):
		integration = f"_dash_{frappe.generate_hash(length=8)}"
		for status in ("Failed", "Error", "Success"):
			frappe.get_doc(
				doctype="Ecommerce Integration Log",
				name=frappe.generate_hash(length=10),
				integration=integration,
				status=status,
			).db_insert()
		registry = Registry(providers=[])

		data = api._logs_section(registry, integration, None, "failed", 1, 10)
		self.assertEqual(data["counts"]["failed"], 2)
		self.assertEqual(sorted(r.status for r in data["rows"]), ["Error", "Failed"])

	def test_writing_an_integration_log_does_not_scan_the_cache(self):
		from ecommerce_core.ecommerce_core.doctype.ecommerce_integration_log import (
			ecommerce_integration_log as log_module,
		)

		with (
			patch.object(frappe.db, "commit"),
			patch.object(frappe.cache, "delete_keys") as delete_keys,
			patch.object(queries, "invalidate_dashboard_cache") as invalidate,
		):
			log_module.create_log("Ecommerce Core", status="Success", message="test", make_new=True)
		invalidate.assert_not_called()
		delete_keys.assert_not_called()

	def _paging_registry(self):
		alpha = self._provider("Alpha", warehouses=[MAPPED_WH])
		beta = self._provider("Beta", warehouses=[MAPPED_WH])
		# A mix of out-of-stock and in-stock items so the status ordering is exercised.
		for qty in (0, 5, 0, 12, 3, 0, 8):
			self._mapped_item(alpha.integration, {MAPPED_WH: qty})
		for qty in (4, 0, 9, 0, 1, 7):
			self._mapped_item(beta.integration, {MAPPED_WH: qty})
		return Registry(providers=[alpha, beta]), alpha

	def _collect_pages(self, registry, integration, page_size, status=None):
		"""Walk every page, asserting no item-row query returns more rows than one page holds."""
		original_sql = frappe.db.sql
		largest = [0]

		def spy(query, *args, **kwargs):
			result = original_sql(query, *args, **kwargs)
			text = str(query)
			# Item-row queries only: status counts are compact GROUP BY totals, and
			# framework queries (meta, settings) are not the dashboard's concern.
			if "`tabEcommerce Item`" in text and "COUNT(" not in text.upper():
				largest.append(len(result))
			return result

		rows, page = [], 1
		with patch.object(frappe.db, "sql", side_effect=spy):
			while True:
				data = self._items_page(registry, integration, page, page_size, status)
				self.assertLessEqual(len(data["rows"]), page_size)
				rows += data["rows"]
				if not data["rows"] or page * page_size >= data["total"]:
					break
				page += 1
		# Loading the catalogue and slicing in Python would show up as one big result.
		self.assertLessEqual(max(largest), page_size)
		return rows, data["total"]

	def _sort_key(self, row):
		return (api.STOCK_ORDER[row["stock_status"]], row["available"], row["item_code"], row["integration"])

	def test_single_integration_pages_in_sql(self):
		registry, alpha = self._paging_registry()
		rows, total = self._collect_pages(registry, alpha.integration, page_size=3)

		self.assertEqual(total, 7)
		self.assertEqual(len({r["name"] for r in rows}), 7)  # every item once, no overlap
		self.assertEqual({r["integration"] for r in rows}, {alpha.integration})
		self.assertEqual(rows, sorted(rows, key=self._sort_key))

	def test_combined_view_pages_in_sql_across_integrations(self):
		registry, _alpha = self._paging_registry()
		rows, total = self._collect_pages(registry, None, page_size=4)

		self.assertEqual(total, 13)
		self.assertEqual(len({r["name"] for r in rows}), 13)
		self.assertEqual(len({r["integration"] for r in rows}), 2)
		self.assertEqual(rows, sorted(rows, key=self._sort_key))
		self.assertEqual({r["platform"] for r in rows}, {"Alpha", "Beta"})

		# A status filter narrows both the rows and the total in the combined view.
		out_rows, out_total = self._collect_pages(registry, None, page_size=2, status="out")
		self.assertEqual(out_total, 5)
		self.assertEqual(len(out_rows), 5)
		self.assertTrue(all(r["stock_status"] == "out" for r in out_rows))
