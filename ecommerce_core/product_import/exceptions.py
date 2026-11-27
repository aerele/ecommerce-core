# Copyright (c) 2026, Aerele Technologies and contributors
# For license information, please see license.txt

"""Exceptions shared by Product Sync adapters and the runner."""

from __future__ import annotations


class TransientProviderError(Exception):
	"""A remote failure worth retrying (throttling, temporary outage).

	``retry_after`` is the number of seconds the provider asked us to wait, when known.
	"""

	def __init__(self, message: str = "", retry_after: float | None = None):
		self.retry_after = retry_after
		self.message = message or "The provider is temporarily unavailable. Please retry."
		super().__init__(self.message)
