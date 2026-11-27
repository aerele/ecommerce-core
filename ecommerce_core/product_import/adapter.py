# Copyright (c) 2026, Aerele Technologies and contributors
# For license information, please see license.txt

"""Base class for Product Sync adapters."""

from __future__ import annotations

from abc import abstractmethod

from ecommerce_core.product_import.exceptions import TransientProviderError
from ecommerce_core.providers.base import BaseProviderAdapter

__all__ = ["ProductImportAdapter", "TransientProviderError"]


class ProductImportAdapter(BaseProviderAdapter):
	"""Contract between a connector and the shared Product Import page."""

	__contract__ = True

	#: Ecommerce Item field holding the store account, for multi-store connectors.
	account_field: str | None = None

	@abstractmethod
	def sync_product(self, product_id: str, account: str | None = None) -> dict:
		"""Create or update the ERPNext Item(s) for one remote product.

		Adapters must NOT call ``frappe.db.commit`` or ``frappe.db.rollback``, nor anything that
		does (for example ``create_log``). The runner wraps each product in a savepoint, and a
		commit or rollback destroys it, breaking per-product failure isolation. Raise on failure
		instead; the runner logs the outcome and rolls back to the savepoint.
		"""

	# -- optional -----------------------------------------------------------------

	def get_products(
		self, limit: int, cursor: str | None = None, search: str | None = None, account: str | None = None
	) -> dict:
		"""One page of the remote catalog."""
		raise NotImplementedError

	def get_provider_count(self, account: str | None = None) -> int:
		"""Total number of remote products (for the stats cards)."""
		raise NotImplementedError

	def sync_all(self, search: str | None = None, account: str | None = None) -> dict:
		"""Custom bulk job. Return ``{"status": "Queued", ...}``."""
		raise NotImplementedError

	def get_sync_status(self, account: str | None = None) -> dict:
		"""``{"running": bool}`` for adapters that manage their own bulk job."""
		raise NotImplementedError

	def get_accounts(self) -> list[dict]:
		"""Enabled store accounts as ``[{"name", "label"}]`` for multi-store connectors."""
		raise NotImplementedError

	def get_product_updated_at(self, product: dict):
		"""Remote last-modified datetime of a listed product (enables incremental skip)."""
		raise NotImplementedError

	# -- capability flags ---------------------------------------------------------

	@property
	def supports_listing(self) -> bool:
		"""True when the subclass overrides ``get_products``."""
		return self.implements("get_products")

	@property
	def supports_search(self) -> bool:
		"""True when listing is supported and the store can filter remotely."""
		return self.supports_listing

	@property
	def supports_bulk(self) -> bool:
		"""True when the subclass overrides ``sync_all``."""
		return self.implements("sync_all")

	@property
	def supports_incremental(self) -> bool:
		"""True when the subclass overrides ``get_product_updated_at``."""
		return self.implements("get_product_updated_at")
