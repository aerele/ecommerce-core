# Copyright (c) 2026, Aerele Technologies and contributors
# For license information, please see license.txt

"""Whitelisted API for the shared Product Sync Desk page."""

from __future__ import annotations

import base64
import json

import frappe
from frappe import _
from frappe.utils import cint, cstr

from ecommerce_core.product_import import runner, status
from ecommerce_core.product_import.constants import (
	BULK_PAGE_SIZE,
	DEFAULT_PAGE_SIZE,
	FILTER_SCAN_PAGE_LIMIT,
	MAX_PAGE_SIZE,
	MAX_SELECTED_SYNC,
	PROVIDER_COUNT_TTL_SECONDS,
	SYNC_FILTERS,
)
from ecommerce_core.product_import.registry import (
	ProductImportProvider,
	get_provider,
	get_rejected_providers,
)
from ecommerce_core.product_import.registry import (
	get_providers as get_registered_providers,
)
from ecommerce_core.utils.integration_log import create_integration_log


@frappe.whitelist(methods=["GET"])
def get_providers() -> list[dict]:
	"""Registered Product Sync providers for the page's provider selector."""
	frappe.only_for("System Manager")
	return [provider.as_dict() for provider in get_registered_providers()]


@frappe.whitelist(methods=["GET"])
def get_provider_diagnostics() -> list[dict]:
	"""Hook entries that were rejected at load time, with the reason."""
	frappe.only_for("System Manager")
	return get_rejected_providers()


@frappe.whitelist(methods=["GET"])
def get_products(
	integration: str | None = None,
	limit: int = 20,
	cursor: str | None = None,
	search: str | None = None,
	sync_filter: str | None = None,
	account: str | None = None,
) -> dict:
	"""One page of provider products, enriched with generic sync status."""
	frappe.only_for("System Manager")
	limit = cint(limit) or DEFAULT_PAGE_SIZE
	limit = min(max(limit, 1), MAX_PAGE_SIZE)
	if sync_filter and sync_filter not in SYNC_FILTERS:
		frappe.throw(_("Unknown sync filter: {0}").format(sync_filter))

	if not cstr(integration).strip():
		return _merged_products_page(limit, cursor, search, sync_filter)

	provider = _get_enabled_provider(integration)
	account = _resolve_account(provider, account)
	return _provider_page(provider, limit, cursor, search, sync_filter, account)


def _provider_page(
	provider: ProductImportProvider,
	limit: int,
	cursor: str | None,
	search: str | None,
	sync_filter: str | None,
	account: str | None = None,
) -> dict:
	"""'limit' enriched rows for one provider, spanning adapter pages as needed."""
	account_filter = provider.account_filter(account)
	filtered = sync_filter in SYNC_FILTERS
	# "synced" comes from local tables, no remote scan.
	local_synced = sync_filter == "synced"
	products: list[dict] = []
	total = None
	adapter_cursor = cursor

	# A status filter scans adapter pages itself until ``limit`` matches are found,
	# so it needs a single pass here; unfiltered pages are stitched in chunks.
	for _scan_page in range(1 if filtered else FILTER_SCAN_PAGE_LIMIT):
		page_size = limit if filtered else min(limit - len(products), BULK_PAGE_SIZE)
		if local_synced:
			result = status.list_mapped_products(
				provider.integration,
				limit=page_size,
				cursor=adapter_cursor,
				search=search,
				synced_only=True,
				account_filter=account_filter,
			)
		elif provider.can_list_products:
			if filtered:
				result = _filtered_provider_page(
					provider, page_size, adapter_cursor, search, sync_filter, account
				)
			else:
				result = _fetch_provider_page(provider, page_size, adapter_cursor, search, account)
		else:
			result = status.list_mapped_products(
				provider.integration,
				limit=page_size,
				cursor=adapter_cursor,
				search=search,
				account_filter=account_filter,
			)

		rows = status.attach_sync_status(provider.integration, result.get("products") or [], account_filter)
		if filtered:
			rows = [p for p in rows if p.get("sync_state") == sync_filter]

		if total is None:
			total = result.get("total")
		products.extend(rows)
		adapter_cursor = result.get("next_cursor")

		if len(products) >= limit or not adapter_cursor:
			break

	return {"products": products, "total": total, "next_cursor": adapter_cursor, "limit": limit}


def _merged_products_page(
	limit: int, cursor: str | None, search: str | None, sync_filter: str | None
) -> dict:
	"""One page stitched across all enabled providers (and their store accounts), in registry order."""
	sources = [
		(provider, account)
		for provider in get_registered_providers()
		if provider.enabled
		for account in (provider.get_accounts() or [None])
	]
	if not sources:
		return {"products": [], "total": 0, "next_cursor": None, "limit": limit, "errors": []}

	start_index, provider_cursor = _decode_merged_cursor(cursor)
	collected: list[dict] = []
	totals: list | None = []
	errors: list[dict] = []
	next_cursor = None

	for index in range(start_index, len(sources)):
		provider, account = sources[index]
		inner_cursor = provider_cursor if index == start_index else None

		# Keep consuming the provider until the page fills, the provider runs
		# out, or its scan cap leaves a cursor to resume from on the next
		# request (otherwise its remaining rows would be skipped).
		while True:
			try:
				page = _provider_page(
					provider,
					limit - len(collected),
					inner_cursor,
					search,
					sync_filter,
					account and account["name"],
				)
			except Exception as e:
				frappe.log_error(title=f"Product Sync: {provider.label} listing failed")
				label = provider.label
				if account:
					label = f"{label} · {account.get('label') or account['name']}"
				errors.append({"integration": provider.integration, "label": label, "error": _short_error(e)})
				inner_cursor = None
				break

			if page.get("total") is None:
				totals = None
			elif totals is not None:
				totals.append(page["total"])

			rows = page.get("products") or []
			for row in rows:
				row["integration"] = provider.integration
				row["provider_label"] = provider.label
				if account:
					row["account"] = account["name"]
					row["account_label"] = account.get("label") or account["name"]
			collected.extend(rows)

			inner_cursor = page.get("next_cursor")
			if len(collected) >= limit or not inner_cursor:
				break

		if len(collected) >= limit:
			if inner_cursor:
				next_cursor = _encode_merged_cursor(index, inner_cursor)
			elif index + 1 < len(sources):
				# Provider boundary reached exactly: continue with the next one.
				next_cursor = _encode_merged_cursor(index + 1, None)
			break

	return {
		"products": collected,
		"total": sum(totals) if totals else None,
		"next_cursor": next_cursor,
		"limit": limit,
		"errors": errors,
	}


def _encode_merged_cursor(index: int, inner_cursor: str | None) -> str:
	"""Wrap provider index + that provider's cursor as an ``m:`` base64-JSON token."""
	payload = json.dumps({"i": index, "c": inner_cursor}, separators=(",", ":"))
	return "m:" + base64.b64encode(payload.encode()).decode()


def _decode_merged_cursor(cursor: str | None) -> tuple[int, str | None]:
	"""Decode an ``m:`` cursor into (provider index, inner cursor); malformed input restarts at 0."""
	if not cursor or not str(cursor).startswith("m:"):
		return 0, None
	try:
		data = json.loads(base64.b64decode(str(cursor)[2:]))
		return max(int(data.get("i") or 0), 0), data.get("c")
	except Exception:
		return 0, None


def _fetch_provider_page(
	provider: ProductImportProvider,
	limit: int,
	cursor: str | None,
	search: str | None,
	account: str | None = None,
) -> dict:
	"""Call the adapter listing, turning remote failures into a readable message."""
	try:
		return (
			provider.adapter.get_products(
				limit=limit, cursor=cursor, search=search, **runner._account_kwargs(account)
			)
			or {}
		)
	except Exception as e:
		frappe.log_error(title=f"Product Sync: {provider.label} listing failed")
		frappe.throw(
			_(
				"Could not fetch products from {0}. Check the connection settings and that the store is reachable. ({1})"
			).format(provider.label, _short_error(e)),
			title=_("{0} unreachable").format(provider.label),
		)


def _short_error(e: Exception) -> str:
	"""First line of an exception, capped at 160 chars, for user-facing messages."""
	text = cstr(e).strip().splitlines()[0] if cstr(e).strip() else e.__class__.__name__
	return text[:160]


def _filtered_provider_page(
	provider: ProductImportProvider,
	limit: int,
	cursor: str | None,
	search: str | None,
	sync_filter: str,
	account: str | None = None,
) -> dict:
	"""Collect 'limit' rows matching 'sync_filter', resuming after the last product shown."""
	adapter_cursor, after_id = _decode_envelope(cursor)
	collected: list[dict] = []
	next_cursor = None
	for _scan_page in range(FILTER_SCAN_PAGE_LIMIT):
		page = _fetch_provider_page(provider, BULK_PAGE_SIZE, adapter_cursor, search, account)
		products = page.get("products") or []
		if after_id is not None:
			products = _products_after(products, after_id)
			after_id = None

		matches = [
			p
			for p in status.attach_sync_status(
				provider.integration, products, provider.account_filter(account)
			)
			if p.get("sync_state") == sync_filter
		]
		take = matches[: limit - len(collected)]
		collected.extend(take)

		if len(collected) >= limit:
			if len(matches) > len(take):
				# Page still has matches: resume on this very page.
				next_cursor = _encode_envelope(adapter_cursor, take[-1].get("id"))
			else:
				next_cursor = _encode_envelope(page.get("next_cursor"))
			break

		adapter_cursor = page.get("next_cursor")
		if not adapter_cursor:
			break
	else:
		# Scan cap reached: continue scanning from the next unconsumed page.
		next_cursor = _encode_envelope(adapter_cursor)

	return {"products": collected, "total": None, "next_cursor": next_cursor, "limit": limit}


def _products_after(products: list, after_id: str) -> list:
	"""Products after 'after_id'; the whole page if it is gone."""
	for index, product in enumerate(products):
		product_id = product.get("id") if isinstance(product, dict) else product
		if cstr(product_id) == cstr(after_id):
			return products[index + 1 :]
	return products


def _encode_envelope(adapter_cursor: str | None, after_id: str | None = None) -> str | None:
	"""Wrap an adapter cursor and last product id as an ``e:`` token."""
	if not adapter_cursor and after_id in (None, ""):
		return None
	payload = json.dumps({"c": adapter_cursor, "a": after_id}, separators=(",", ":"))
	return "e:" + base64.b64encode(payload.encode()).decode()


def _decode_envelope(cursor: str | None) -> tuple[str | None, str | None]:
	"""Decode an ``e:`` cursor into (adapter cursor, last product id)."""
	if not cursor or not str(cursor).startswith("e:"):
		return cursor, None
	try:
		data = json.loads(base64.b64decode(str(cursor)[2:]))
		after_id = data.get("a")
		return data.get("c"), None if after_id in (None, "") else cstr(after_id)
	except Exception:
		return None, None


@frappe.whitelist(methods=["GET"])
def get_stats(integration: str, account: str | None = None) -> dict:
	"""Generic sync statistics; provider count when the adapter can supply it."""
	provider = _get_provider(integration)
	account = _resolve_account(provider, account)

	provider_count = None
	if provider.enabled and provider.implements("get_provider_count"):
		cache_key = f"ecommerce_core:product_count:{provider.integration}"
		if account:
			cache_key += f":{account}"
		cached = frappe.cache.get_value(cache_key)
		if cached is not None:
			provider_count = cint(cached)
		else:
			try:
				provider_count = cint(provider.adapter.get_provider_count(**runner._account_kwargs(account)))
				frappe.cache.set_value(cache_key, provider_count, expires_in_sec=PROVIDER_COUNT_TTL_SECONDS)
			except Exception:
				# Stats must still render, but never hide why the count is missing.
				frappe.log_error(title=f"{provider.integration}: product count failed")
				provider_count = None

	stats = status.get_stats(
		provider.integration, provider_count=provider_count, account_filter=provider.account_filter(account)
	)
	stats["enabled"] = provider.enabled
	return stats


@frappe.whitelist(methods=["POST"])
def sync_product(integration: str, product_id: str, account: str | None = None) -> dict:
	"""Sync or re-sync a single provider product through its adapter."""
	provider = _get_enabled_provider(integration)
	account = _resolve_account(provider, account)
	product_id = cstr(product_id).strip()
	if not product_id:
		frappe.throw(_("product_id is required"))

	try:
		result = provider.adapter.sync_product(product_id, **runner._account_kwargs(account))
	except Exception as exc:
		create_integration_log(
			provider.integration,
			status="Failure",
			message=_("Product {0} sync failed").format(product_id),
			request_data={"product_id": product_id, **runner._account_kwargs(account)},
			exception=exc,
			rollback=True,
		)
		return {"ok": False, "error": _("Product sync failed. See the Integration Log for details.")}

	return {"ok": True, **(result or {})}


@frappe.whitelist(methods=["POST"])
def sync_all(
	integration: str,
	search: str | None = None,
	sync_filter: str | None = None,
	force_full: bool | int | str = False,
	account: str | None = None,
) -> dict:
	"""Queue a bulk product sync (generic runner or adapter-managed)."""
	provider = _get_enabled_provider(integration)
	return runner.enqueue_sync_all(
		provider,
		search=cstr(search).strip() or None,
		sync_filter=cstr(sync_filter).strip() or None,
		force_full=bool(cint(force_full)),
		account=_resolve_account(provider, account),
	)


@frappe.whitelist(methods=["POST"])
def sync_selected(
	integration: str,
	product_ids: str | list,
	labels: str | dict | None = None,
	account: str | None = None,
) -> dict:
	"""Queue a bulk sync restricted to the selected provider products."""
	provider = _get_enabled_provider(integration)
	account = _resolve_account(provider, account)

	if isinstance(product_ids, str):
		try:
			product_ids = json.loads(product_ids)
		except ValueError:
			frappe.throw(_("product_ids must be valid JSON"))
	if not isinstance(product_ids, list):
		frappe.throw(_("product_ids must be a list of product ids"))

	product_ids = [cstr(pid).strip() for pid in product_ids if cstr(pid).strip()]
	if not product_ids:
		frappe.throw(_("Select at least one product to sync."))
	if len(product_ids) > MAX_SELECTED_SYNC:
		frappe.throw(_("You can sync at most {0} products at a time.").format(MAX_SELECTED_SYNC))

	names = _validate_labels(labels, product_ids)

	return runner.enqueue_sync_selected(provider, product_ids, labels=names, account=account)


def _validate_labels(labels: str | dict | None, product_ids: list[str]) -> dict[str, str]:
	"""Keep only display names for the selected ids, length-capped."""
	if labels is None:
		return {}
	if isinstance(labels, str):
		try:
			labels = json.loads(labels)
		except ValueError:
			frappe.throw(_("labels must be valid JSON"))
	if not isinstance(labels, dict):
		frappe.throw(_("labels must be a map of product id to name"))

	names = {cstr(k).strip(): cstr(v).strip()[:140] for k, v in labels.items() if cstr(k).strip()}
	return {pid: names[pid] for pid in product_ids if pid in names}


@frappe.whitelist(methods=["GET"])
def get_sync_status(integration: str, account: str | None = None) -> dict:
	"""Running/enabled state and realtime event name for one provider's bulk sync."""
	provider = _get_provider(integration)
	account = _resolve_account(provider, account)
	return {
		"running": runner.is_sync_running(provider, account),
		"enabled": provider.enabled,
		"event": provider.event_name_for(account),
		"account": account,
	}


def _resolve_account(provider: ProductImportProvider, account: str | None) -> str | None:
	"""Validate 'account' against the provider's store accounts; default to the first one."""
	names = [a["name"] for a in provider.get_accounts()]
	if not names:
		return None
	account = cstr(account).strip()
	if not account:
		return names[0]
	if account not in names:
		frappe.throw(_("{0} is not an enabled {1} store account.").format(account, provider.label))
	return account


def _get_provider(integration: str) -> ProductImportProvider:
	"""Resolve an integration name to its registered provider (System Manager only)."""
	frappe.only_for("System Manager")
	return get_provider(integration)


def _get_enabled_provider(integration: str) -> ProductImportProvider:
	"""Like ``_get_provider``, but throws a user-facing error when disabled."""
	provider = _get_provider(integration)
	if not provider.enabled:
		if provider.settings_doctype:
			frappe.throw(
				_("{0} is disabled. Enable it in {1}.").format(provider.label, _(provider.settings_doctype))
			)
		frappe.throw(_("{0} is disabled.").format(provider.label))
	return provider
