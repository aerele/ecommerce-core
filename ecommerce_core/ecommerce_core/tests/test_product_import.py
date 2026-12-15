# Copyright (c) 2026, Aerele Technologies and contributors
# For license information, please see license.txt

"""Regression tests for the shared Product Import engine."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ecommerce_core.product_import import api as import_api
from ecommerce_core.product_import import runner
from ecommerce_core.product_import.registry import ProductImportProvider


def _stub_provider(integration="Stub", label="Stub", adapter=None):
	"""Real provider wrapper around a bare adapter, so per-account helpers behave as in production."""
	return ProductImportProvider(
		integration=integration, label=label, adapter_path="", adapter=adapter or object()
	)


class TestFilteredPagination(IntegrationTestCase):
	"""Filtered product listing must page through every match."""

	def test_envelope_keeps_resume_point_without_adapter_cursor(self):
		"""A cursor-less adapter must not end pagination while matches remain."""
		token = import_api._encode_envelope(None, "P7")
		self.assertIsNotNone(token)
		self.assertEqual(import_api._decode_envelope(token), (None, "P7"))
		self.assertIsNone(import_api._encode_envelope(None))

	def test_first_provider_page_with_more_matches_than_limit(self):
		"""Filtering on the first page of a cursor-less adapter must offer a next page."""
		provider = _stub_provider("stub")
		page = {
			"total": 30,
			"products": [{"id": str(i)} for i in range(30)],
			"next_cursor": None,
		}
		with (
			patch.object(
				import_api.status,
				"attach_sync_status",
				side_effect=lambda integ, products, *_args, **_kw: [
					dict(p, sync_state="unsynced") for p in products
				],
			),
			patch.object(import_api, "_fetch_provider_page", return_value=page),
		):
			first = import_api._filtered_provider_page(provider, 10, None, None, "unsynced")
			second = import_api._filtered_provider_page(provider, 10, first["next_cursor"], None, "unsynced")
			third = import_api._filtered_provider_page(provider, 10, second["next_cursor"], None, "unsynced")

		self.assertEqual([p["id"] for p in first["products"]], [str(i) for i in range(0, 10)])
		self.assertIsNotNone(first["next_cursor"])
		self.assertEqual([p["id"] for p in second["products"]], [str(i) for i in range(10, 20)])
		self.assertEqual([p["id"] for p in third["products"]], [str(i) for i in range(20, 30)])
		self.assertIsNone(third["next_cursor"])

	def test_products_synced_between_pages_do_not_shift_the_next_page(self):
		"""Products synced between pages must not be skipped."""
		provider = _stub_provider("stub")
		page = {"total": 35, "products": [{"id": str(i)} for i in range(35)], "next_cursor": None}
		synced: set[str] = set()

		def attach(integ, products, *_args, **_kw):
			return [dict(p, sync_state="synced" if p["id"] in synced else "unsynced") for p in products]

		with (
			patch.object(import_api.status, "attach_sync_status", side_effect=attach),
			patch.object(import_api, "_fetch_provider_page", return_value=page),
		):
			first = import_api._filtered_provider_page(provider, 20, None, None, "unsynced")
			synced.update(p["id"] for p in first["products"])
			second = import_api._filtered_provider_page(provider, 20, first["next_cursor"], None, "unsynced")

		self.assertEqual([p["id"] for p in first["products"]], [str(i) for i in range(20)])
		self.assertEqual([p["id"] for p in second["products"]], [str(i) for i in range(20, 35)])
		self.assertIsNone(second["next_cursor"])

	def test_missing_resume_product_repeats_rather_than_skips(self):
		"""A missing resume product restarts the page."""
		self.assertEqual(
			import_api._products_after([{"id": "1"}, {"id": "2"}], "9"), [{"id": "1"}, {"id": "2"}]
		)
		self.assertEqual(import_api._products_after([{"id": 1}, {"id": 2}], "1"), [{"id": 2}])


class TestLockOwnership(IntegrationTestCase):
	"""A sync run must stop once it no longer owns the lock."""

	def test_run_stops_when_the_lock_was_taken_over(self):
		"""A lost lock must stop the run instead of double-syncing."""
		provider = _stub_provider("stub")
		with patch.object(runner, "_refresh_lock", return_value=False):
			with self.assertRaises(frappe.exceptions.ValidationError):
				runner._require_lock(provider, "token")


class TestRetryWrapper(IntegrationTestCase):
	"""Input validation for the retry entry point."""

	def test_retry_rejects_payloads_without_integration(self):
		"""A retry payload without an integration must be rejected."""
		with self.assertRaises(frappe.exceptions.ValidationError):
			runner.retry_bulk_sync_job(payload=None, request_id="LOG-1")
		with self.assertRaises(frappe.exceptions.ValidationError):
			runner.retry_bulk_sync_job(payload={"search": None})


class TestLockRelease(IntegrationTestCase):
	"""Releasing the lock must only remove a lock owned by the caller."""

	def _provider(self):
		"""Stub provider with a unique lock key for this test."""
		return _stub_provider("Test Release Lock")

	def tearDown(self):
		"""Remove any lock left behind by the test."""
		frappe.cache.delete_value(runner._lock_key(self._provider()))

	def test_release_keeps_a_lock_owned_by_another_run(self):
		"""Releasing with a foreign token must keep the lock; the owner's token removes it."""
		provider = self._provider()
		token = runner._acquire_lock(provider)
		self.assertTrue(token)
		runner._release_lock(provider, "someone-else")
		self.assertTrue(frappe.cache.exists(runner._lock_key(provider)))
		runner._release_lock(provider, token)
		self.assertFalse(frappe.cache.exists(runner._lock_key(provider)))


class _EnabledAdapter:
	"""Enabled adapter stub; ``accounts`` makes it a multi-store provider."""

	def __init__(self, enabled=True, accounts=None):
		self._enabled = enabled
		self._accounts = accounts

	def is_enabled(self):
		return self._enabled

	def __getattr__(self, name):
		if name == "get_accounts" and self._accounts is not None:
			return lambda: [{"name": a, "label": a} for a in self._accounts]
		raise AttributeError(name)


class TestRetryReusesLog(IntegrationTestCase):
	"""Retry must reuse the original log and never leave it stuck in Queued."""

	def _make_log(self):
		"""Create a failed sync log to retry and return its name."""
		from ecommerce_core.utils.integration_log import create_integration_log

		log = create_integration_log(
			"Ecommerce Core",
			status="Error",
			message="boom",
			method=f"{runner.__name__}.retry_bulk_sync_job",
			make_new=True,
		)
		return log.name

	def test_retry_requeues_the_same_log(self):
		"""A successful retry must enqueue on the same log and mark it Queued."""
		log_name = self._make_log()
		provider = _stub_provider("Ecommerce Core", adapter=_EnabledAdapter())
		with (
			patch.object(runner, "get_provider", return_value=provider),
			patch.object(runner, "is_sync_running", return_value=False),
			patch.object(runner, "_acquire_lock", return_value="tok"),
			patch.object(runner.frappe, "enqueue") as enqueue,
		):
			runner.retry_bulk_sync_job(payload={"integration": "Ecommerce Core"}, request_id=log_name)

		self.assertEqual(enqueue.call_args.kwargs["log_name"], log_name)
		self.assertEqual(frappe.db.get_value("Ecommerce Integration Log", log_name, "status"), "Queued")

	def test_retry_while_busy_marks_log_error(self):
		"""A retry while a sync is running must mark the log as Error."""
		log_name = self._make_log()
		frappe.db.set_value("Ecommerce Integration Log", log_name, "status", "Queued")
		provider = _stub_provider("Ecommerce Core", adapter=_EnabledAdapter())
		with (
			patch.object(runner, "get_provider", return_value=provider),
			patch.object(runner, "is_sync_running", return_value=True),
		):
			runner.retry_bulk_sync_job(payload={"integration": "Ecommerce Core"}, request_id=log_name)

		status, message = frappe.db.get_value("Ecommerce Integration Log", log_name, ["status", "message"])
		self.assertEqual(status, "Error")
		self.assertIn("already running", message)

	def _retry_should_fail(self, provider, payload, expected):
		"""Assert the retry raises, enqueues nothing, and marks the log Error with ``expected``."""
		log_name = self._make_log()
		frappe.db.set_value("Ecommerce Integration Log", log_name, "status", "Queued")
		with (
			patch.object(runner, "get_provider", return_value=provider),
			patch.object(runner, "is_sync_running", return_value=False),
			patch.object(runner, "_acquire_lock", return_value="tok"),
			patch.object(runner.frappe, "enqueue") as enqueue,
		):
			with self.assertRaises(frappe.exceptions.ValidationError):
				runner.retry_bulk_sync_job(payload=payload, request_id=log_name)

		enqueue.assert_not_called()
		status, message = frappe.db.get_value("Ecommerce Integration Log", log_name, ["status", "message"])
		self.assertEqual(status, "Error")
		self.assertIn(expected, message)

	def test_retry_of_disabled_integration_marks_log_error(self):
		"""Retrying a disabled integration must fail and mark the log Error."""
		provider = _stub_provider("Ecommerce Core", adapter=_EnabledAdapter(enabled=False))
		self._retry_should_fail(provider, {"integration": "Ecommerce Core"}, "disabled")

	def test_retry_for_removed_store_marks_log_error(self):
		"""Retrying for a store that is no longer enabled must fail and mark the log Error."""
		provider = _stub_provider("Ecommerce Core", adapter=_EnabledAdapter(accounts=["a.example"]))
		payload = {"integration": "Ecommerce Core", "account": "gone.example"}
		self._retry_should_fail(provider, payload, "not an enabled")

	def test_retry_without_account_on_multi_store_marks_log_error(self):
		"""Retrying without a store when several stores exist must fail and mark the log Error."""
		provider = _stub_provider(
			"Ecommerce Core", adapter=_EnabledAdapter(accounts=["a.example", "b.example"])
		)
		self._retry_should_fail(provider, {"integration": "Ecommerce Core"}, "several stores")

	def test_retry_without_account_on_single_store_uses_that_store(self):
		"""Retrying without a store when only one store exists must use that store."""
		log_name = self._make_log()
		provider = _stub_provider("Ecommerce Core", adapter=_EnabledAdapter(accounts=["a.example"]))
		with (
			patch.object(runner, "get_provider", return_value=provider),
			patch.object(runner, "enqueue_sync_all", return_value={"log": log_name}) as sync_all,
		):
			runner.retry_bulk_sync_job(payload={"integration": "Ecommerce Core"}, request_id=log_name)

		self.assertEqual(sync_all.call_args.kwargs["account"], "a.example")


class TestTransientClassification(IntegrationTestCase):
	def test_transient_errors(self):
		import urllib.error

		import requests

		from ecommerce_core.product_import.adapter import TransientProviderError

		http_503 = requests.exceptions.HTTPError(
			response=type("R", (), {"status_code": 503, "headers": {}})()
		)
		url_429 = urllib.error.HTTPError("https://x", 429, "Too Many", {}, None)
		url_500 = urllib.error.HTTPError("https://x", 500, "Server", {}, None)
		url_404 = urllib.error.HTTPError("https://x", 404, "Nope", {}, None)
		self.assertTrue(runner._is_transient(TransientProviderError("throttled")))
		self.assertTrue(runner._is_transient(http_503))
		self.assertTrue(runner._is_transient(url_429))
		self.assertTrue(runner._is_transient(url_500))
		self.assertFalse(runner._is_transient(url_404))
		self.assertFalse(runner._is_transient(frappe.ValidationError("bad")))

	def test_retry_after_is_used(self):
		from ecommerce_core.product_import.exceptions import TransientProviderError

		delay = runner._retry_delay(TransientProviderError("throttled", retry_after=7), 0)
		self.assertGreaterEqual(delay, 7)
		self.assertLess(delay, 8.01)
		self.assertIn("throttled", str(TransientProviderError("throttled")))
		self.assertTrue(str(TransientProviderError()))
		# Without retry_after the normal backoff applies (>= 2s for attempt 0).
		self.assertGreaterEqual(
			runner._retry_delay(TransientProviderError("x"), 0), runner.FETCH_BACKOFF_SECONDS
		)


class TestRetryFinishedBulkLog(IntegrationTestCase):
	"""Failed / Partial Success bulk logs retry only their failed ids."""

	def _make_log(self, status, failed_ids, failed, method=None, request_data=None):
		import json

		from ecommerce_core.utils.integration_log import create_integration_log

		log = create_integration_log(
			"Ecommerce Core",
			status=status,
			message="done",
			method=method or f"{runner.__name__}.retry_bulk_sync_job",
			make_new=True,
			request_data=request_data or {"integration": "Ecommerce Core", "product_ids": ["A", "B", "C"]},
			response_data={"created": 2, "failed": failed, "failed_ids": failed_ids},
		)
		return log.name

	def _retry(self, log_name):
		from ecommerce_core.ecommerce_core.doctype.ecommerce_integration_log import (
			ecommerce_integration_log as log_module,
		)

		provider = _stub_provider("Ecommerce Core", adapter=_EnabledAdapter())
		with (
			patch.object(log_module.frappe, "only_for"),
			patch.object(log_module.frappe, "enqueue") as enqueue,
		):
			log_module._retry_job(log_name)
		if not enqueue.called:
			return None, provider
		kwargs = enqueue.call_args.kwargs
		with (
			patch.object(runner, "get_provider", return_value=provider),
			patch.object(runner, "is_sync_running", return_value=False),
			patch.object(runner, "_acquire_lock", return_value="tok"),
			patch.object(runner.frappe, "enqueue") as run_enqueue,
		):
			runner.retry_bulk_sync_job(payload=kwargs["payload"], request_id=kwargs["request_id"])
		return run_enqueue.call_args.kwargs, provider

	def test_partial_success_retries_only_failed_ids(self):
		log_name = self._make_log("Partial Success", ["B"], 1)
		kwargs, _provider = self._retry(log_name)
		self.assertEqual(kwargs["product_ids"], ["B"])
		self.assertEqual(kwargs["log_name"], log_name)
		doc = frappe.get_doc("Ecommerce Integration Log", log_name)
		self.assertEqual(doc.status, "Queued")
		self.assertFalse(doc.response_data)

	def test_non_bulk_partial_success_is_noop(self):
		log_name = self._make_log("Partial Success", ["B"], 1, method="some.other.method")
		kwargs, _provider = self._retry(log_name)
		self.assertIsNone(kwargs)
		self.assertEqual(
			frappe.db.get_value("Ecommerce Integration Log", log_name, "status"), "Partial Success"
		)

	def test_failed_at_cap_reruns_full_scope(self):
		from ecommerce_core.product_import.constants import MAX_FAILED_IDS

		log_name = self._make_log("Failed", ["B"], MAX_FAILED_IDS)
		kwargs, _provider = self._retry(log_name)
		self.assertEqual(kwargs["product_ids"], ["A", "B", "C"])
