"""Search by till receipt number and reprint banner/logging in pos_expenses.

Self-skips when pos_outbox is not installed on the site.
"""

import json
import random
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.utils import now_datetime

from pos_expenses.api import (
	get_full_print_url,
	get_partial_print_url,
	get_pos_invoices_for_reprint,
)
from pos_expenses.tests.pos_session_fixtures import COMPANY, WAREHOUSE, POSSessionFixtureBed


def _pos_outbox_installed():
	return "pos_outbox" in frappe.get_installed_apps()


class PosExpensesTillReceiptSearchTest(POSSessionFixtureBed):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not _pos_outbox_installed():
			raise unittest.SkipTest("requires pos_outbox to be installed")
		if not frappe.get_meta("POS Invoice").has_field("till_receipt_no"):
			raise unittest.SkipTest("requires the POS Invoice till_receipt_no field")

	def _submitted_invoice(self, receipt):
		self.open_pos()
		self.stock_in(1)
		pi = self.create_pi(qty=1)
		pi.till_receipt_no = receipt
		pi.save(ignore_permissions=True)
		pi.submit()
		return pi.name

	def _make_held_entry(self, receipt):
		device = frappe.get_doc(
			{
				"doctype": "POS Till Device",
				"code": f"T{random.randint(10, 99)}",
				"company": COMPANY,
				"pos_profile": self.profile.name,
				"status": "Active",
			}
		).insert(ignore_permissions=True)
		payload = {
			"doctype": "POS Invoice",
			"customer": self.customer,
			"company": COMPANY,
			"pos_profile": self.profile.name,
			"is_pos": 1,
			"update_stock": 0,
			"items": [
				{
					"item_code": self.item_code,
					"qty": 1,
					"rate": 100,
					"uom": "Nos",
					"conversion_factor": 1,
					"warehouse": WAREHOUSE,
				}
			],
			"payments": [{"mode_of_payment": "Cash", "amount": 100}],
		}
		return frappe.get_doc(
			{
				"doctype": "POS Outbox Entry",
				"device": device.name,
				"seq": 1,
				"till_receipt_no": receipt,
				"user": frappe.session.user,
				"pos_profile": self.profile.name,
				"schema_version": 1,
				"payload_hash": "test-hash",
				"payload": payload,
				"mode": "offline",
				"sale_time": now_datetime(),
				"status": "held",
				"message": "Payment does not match the server total",
			}
		).insert(ignore_permissions=True)

	def test_reprint_search_matches_till_receipt_no(self):
		invoice = self._submitted_invoice("T7-000123")
		held = self._make_held_entry("T7-000999")

		rows = get_pos_invoices_for_reprint(search_term="T7-000123")
		by_name = {row["name"]: row for row in rows}
		self.assertIn(invoice, by_name)
		self.assertEqual(by_name[invoice]["till_receipt_no"], "T7-000123")

		prefix_rows = get_pos_invoices_for_reprint(search_term="T7-0001")
		self.assertIn(invoice, [row["name"] for row in prefix_rows])

		# Prefix match, not contains.
		suffix_rows = get_pos_invoices_for_reprint(search_term="000123")
		self.assertNotIn(invoice, [row["name"] for row in suffix_rows])

		held_rows = get_pos_invoices_for_reprint(search_term="T7-0009")
		held_matches = [row for row in held_rows if row["name"] == held.name]
		self.assertEqual(len(held_matches), 1)
		self.assertEqual(held_matches[0]["status"], "Held (owner must release)")
		self.assertEqual(held_matches[0]["till_receipt_no"], "T7-000999")

	def test_reprint_logs_comment(self):
		invoice = self._submitted_invoice("T7-000124")
		item_name = frappe.db.get_value("POS Invoice Item", {"parent": invoice}, "name")
		captured = {}

		def fake_get_print(**kwargs):
			captured["reprint"] = frappe.form_dict.get("reprint")
			captured["doc_reprint"] = getattr(kwargs.get("doc"), "reprint", None)
			return "<html><body>receipt</body></html>"

		with mock.patch("frappe.utils.print_utils.get_print", side_effect=fake_get_print):
			result = get_partial_print_url(
				invoice_name=invoice,
				selected_items=json.dumps([item_name]),
			)

		self.assertTrue(result["url"])
		self.assertEqual(captured["reprint"], 1)
		self.assertEqual(captured["doc_reprint"], 1)
		self.assertIsNone(frappe.form_dict.get("reprint"))

		comments = frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "POS Invoice",
				"reference_name": invoice,
				"content": ["like", "Reprinted by %"],
			},
			fields=["content"],
		)
		self.assertEqual(len(comments), 1)
		self.assertEqual(comments[0].content, f"Reprinted by {frappe.session.user}")

		key = parse_qs(urlparse(result["url"]).query)["key"][0]
		cached = frappe.cache().get_value(f"reprint_parts:{key}")
		self.assertIn("REPRINT", cached["html"])

		with mock.patch("frappe.utils.print_utils.get_print", side_effect=fake_get_print):
			full = get_full_print_url(invoice_name=invoice)

		self.assertTrue(full["url"])
		self.assertEqual(captured["reprint"], 1)
		self.assertEqual(captured["doc_reprint"], 1)
		comments = frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "POS Invoice",
				"reference_name": invoice,
				"content": ["like", "Reprinted by %"],
			},
			fields=["content"],
		)
		self.assertEqual(len(comments), 2)
		full_key = parse_qs(urlparse(full["url"]).query)["key"][0]
		full_cached = frappe.cache().get_value(f"reprint_parts:{full_key}")
		self.assertIn("REPRINT", full_cached["html"])
