import hashlib
import json

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, get_time, today


@frappe.whitelist()
def post_expense(
	posting_date: str | None = None,
	expense_account: str | None = None,
	amount: float = 0,
	remarks: str | None = None,
):
	frappe.has_permission("Journal Entry", "create", throw=True)

	if amount <= 0:
		frappe.throw(_("Expense amount must be greater than zero."))

	real_account, company = frappe.db.get_value(
		"POS Expense Account", expense_account, ["account", "company"]
	) or (None, None)
	if not real_account:
		frappe.throw(_("POS Expense Account '{0}' not found.").format(frappe.bold(expense_account)))

	# Post against the mapping's own company — the expense belongs to the
	# mapping record, not to the operator's default company.
	payment_account = frappe.db.get_value("Account", {"account_type": "Cash", "company": company})
	if not payment_account:
		frappe.throw(_("Could not find a default Cash account for this company."))

	expense_currency = frappe.db.get_value("Account", real_account, "account_currency")
	payment_currency = frappe.db.get_value("Account", payment_account, "account_currency")

	if expense_currency != payment_currency:
		frappe.throw(
			_(
				"Expense account {0} is in {1} but the Cash account is in {2}. Please use accounts in the same currency."
			).format(frappe.bold(real_account), expense_currency, payment_currency)
		)

	je = frappe.new_doc("Journal Entry")
	je.voucher_type = "Journal Entry"
	je.company = company
	je.posting_date = posting_date or today()
	je.remark = remarks

	je.append(
		"accounts",
		{"account": real_account, "debit_in_account_currency": flt(amount), "credit_in_account_currency": 0},
	)

	je.append(
		"accounts",
		{
			"account": payment_account,
			"debit_in_account_currency": 0,
			"credit_in_account_currency": flt(amount),
		},
	)

	je.insert()
	je.submit()

	return je.name


# Used by POS Expense Account form to filter account selector
# to only leaf accounts under the Indirect Expenses group of a company.
@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def indirect_expense_account_query(
	doctype: str = "Account",
	txt: str = "",
	searchfield: str = "name",
	start: int = 0,
	page_len: int = 20,
	filters: dict | None = None,
):
	indirect = frappe.db.get_value(
		"Account",
		{
			"account_name": "Indirect Expenses",
			"root_type": "Expense",
			"is_group": 1,
			"company": filters.get("company"),
		},
		["lft", "rgt"],
		as_dict=True,
	)

	if not indirect:
		return []

	search_pattern = f"%{txt}%" if txt else "%"

	return frappe.db.sql(
		"""
		SELECT name, account_name
		FROM `tabAccount`
		WHERE lft > %(lft)s
		  AND rgt < %(rgt)s
		  AND is_group = 0
		  AND (name LIKE %(txt)s OR account_name LIKE %(txt)s)
		ORDER BY lft
		LIMIT %(page_len)s OFFSET %(start)s
	""",
		{
			"lft": indirect.lft,
			"rgt": indirect.rgt,
			"txt": search_pattern,
			"page_len": page_len,
			"start": start,
		},
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def pos_expense_account_query(
	doctype: str = "POS Expense Account",
	txt: str = "",
	searchfield: str = "friendly_name",
	start: int = 0,
	page_len: int = 20,
	filters: dict | None = None,
):
	"""Return POS Expense Accounts with profile-aware override logic.

	Profile-specific records (matching filters.pos_profile) override
	system defaults (pos_profile IS NULL). Disabled records are excluded.
	"""
	pos_profile = filters.get("pos_profile")
	company = filters.get("company")

	search_pattern = f"%{txt}%" if txt else "%"

	if pos_profile:
		return frappe.db.sql(
			"""
			SELECT name, friendly_name
			FROM (
				SELECT name, friendly_name, account, 1 AS priority
				FROM `tabPOS Expense Account`
				WHERE pos_profile = %(pos_profile)s
				  AND company = %(company)s
				  AND enabled = 1
				  AND (friendly_name LIKE %(txt)s OR account LIKE %(txt)s)

				UNION ALL

				SELECT name, friendly_name, account, 2 AS priority
				FROM `tabPOS Expense Account`
				WHERE pos_profile IS NULL
				  AND company = %(company)s
				  AND enabled = 1
				  AND (friendly_name LIKE %(txt)s OR account LIKE %(txt)s)
				  AND account NOT IN (
					  SELECT account FROM `tabPOS Expense Account`
					  WHERE pos_profile = %(pos_profile)s
					    AND company = %(company)s
				  )
			) AS merged
			ORDER BY priority, friendly_name
			LIMIT %(page_len)s OFFSET %(start)s
			""",
			{
				"pos_profile": pos_profile,
				"company": company,
				"txt": search_pattern,
				"page_len": page_len,
				"start": start,
			},
		)
	else:
		return frappe.db.sql(
			"""
			SELECT name, friendly_name
			FROM `tabPOS Expense Account`
			WHERE pos_profile IS NULL
			  AND company = %(company)s
			  AND enabled = 1
			  AND (friendly_name LIKE %(txt)s OR account LIKE %(txt)s)
			ORDER BY friendly_name
			LIMIT %(page_len)s OFFSET %(start)s
			""",
			{
				"company": company,
				"txt": search_pattern,
				"page_len": page_len,
				"start": start,
			},
		)


def _bounded_limit(limit: int, default: int = 50) -> int:
	"""HTTP params arrive as strings; coerce and clamp to a sane range."""
	value = cint(limit) or default
	return max(1, min(value, 500))


HELD_ENTRY_STATUS = "Held (owner must release)"
REPRINT_BANNER = (
	'<div class="reprint-banner" style="text-align:center;font-weight:700;'
	"font-size:18px;letter-spacing:4px;border:2px solid #000;padding:4px;"
	'margin:0 0 8px 0;">REPRINT</div>'
)


def _escape_like(value):
	"""Escape LIKE wildcards so a search term matches literally."""
	return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _payload_dict(raw):
	if isinstance(raw, str):
		try:
			return frappe.parse_json(raw) or {}
		except Exception:
			return {}
	return raw if isinstance(raw, dict) else {}


def _held_entry_rows(search_term=None, limit=50, *, date=None, from_time=None, to_time=None):
	"""Held POS Outbox Entries matching the till receipt prefix, as list rows."""
	if "pos_outbox" not in frappe.get_installed_apps():
		return []
	if not frappe.db.exists("DocType", "POS Outbox Entry"):
		return []

	filters = {"status": "held", "user": frappe.session.user}
	if search_term:
		filters["till_receipt_no"] = ["like", f"{_escape_like(search_term)}%"]

	entries = frappe.get_all(
		"POS Outbox Entry",
		filters=filters,
		fields=["name", "till_receipt_no", "sale_time", "user", "pos_profile", "payload"],
		order_by="sale_time desc",
	)

	from_time_value = get_time(from_time) if from_time else None
	to_time_value = get_time(to_time) if to_time else None
	rows = []
	for entry in entries:
		sale_time = get_datetime(entry.sale_time) if entry.sale_time else None
		if date and (not sale_time or sale_time.date().isoformat() != str(date)):
			continue
		if from_time_value and (not sale_time or sale_time.time() < from_time_value):
			continue
		if to_time_value and (not sale_time or sale_time.time() > to_time_value):
			continue

		payload = _payload_dict(entry.payload)
		items = payload.get("items") or []
		payments = payload.get("payments") or []
		total = payload.get("grand_total")
		if total in (None, ""):
			if payments:
				total = sum(flt(row.get("amount")) for row in payments)
			else:
				total = sum(flt(item.get("qty")) * flt(item.get("rate")) for item in items)

		customer = payload.get("customer")
		customer_name = payload.get("customer_name") or (
			frappe.db.get_value("Customer", customer, "customer_name") if customer else None
		)
		currency = payload.get("currency")
		if not currency and entry.pos_profile:
			company = frappe.db.get_value("POS Profile", entry.pos_profile, "company")
			if company:
				currency = frappe.db.get_value("Company", company, "default_currency")

		rows.append(
			{
				"name": entry.name,
				"customer": customer,
				"customer_name": customer_name or entry.till_receipt_no or "",
				"status": HELD_ENTRY_STATUS,
				"grand_total": flt(total),
				"currency": currency or "",
				"posting_date": sale_time.date().isoformat() if sale_time else None,
				"posting_time": sale_time.strftime("%H:%M:%S") if sale_time else None,
				"paid_amount": flt(total),
				"total_qty": sum(flt(item.get("qty")) for item in items),
				"owner": entry.user,
				"till_receipt_no": entry.till_receipt_no,
				"pos_outbox_entry": entry.name,
				"is_held": 1,
			}
		)
	return rows[:limit]


@frappe.whitelist()
def get_pos_invoices_for_reprint(
	date: str | None = None,
	from_time: str | None = None,
	to_time: str | None = None,
	status: str | None = None,
	search_term: str | None = None,
	limit: int = 50,
):
	filters = {"docstatus": 1}

	if date:
		filters["posting_date"] = date

	if status and status != "All":
		filters["status"] = status

	if from_time and to_time:
		filters["posting_time"] = ["between", [from_time, to_time]]
	elif from_time:
		filters["posting_time"] = [">=", from_time]
	elif to_time:
		filters["posting_time"] = ["<=", to_time]

	has_till_receipt_no = frappe.get_meta("POS Invoice").has_field("till_receipt_no")

	or_filters = None
	if search_term:
		escaped_search_term = _escape_like(search_term)
		or_filters = {
			"name": ["like", f"%{escaped_search_term}%"],
			"customer_name": ["like", f"%{escaped_search_term}%"],
		}
		if has_till_receipt_no:
			or_filters["till_receipt_no"] = ["like", f"{escaped_search_term}%"]

	fields = [
		"name",
		"customer",
		"customer_name",
		"status",
		"grand_total",
		"currency",
		"posting_date",
		"posting_time",
		"paid_amount",
		"total_qty",
		"owner",
	]
	if has_till_receipt_no:
		fields.append("till_receipt_no")

	limit = _bounded_limit(limit)
	invoices = frappe.get_all(
		"POS Invoice",
		filters=filters,
		or_filters=or_filters,
		fields=fields,
		order_by="posting_date desc, posting_time desc",
		limit=limit,
	)

	if has_till_receipt_no:
		invoices.extend(
			_held_entry_rows(
				search_term=search_term,
				limit=limit,
				date=date,
				from_time=from_time,
				to_time=to_time,
			)
		)

	return invoices


def _usable_print_format(name):
	"""`name` if it is an existing, enabled Print Format, else None."""
	if not name:
		return None
	disabled = frappe.db.get_value("Print Format", name, "disabled")
	if disabled is None:
		# deleted or renamed: printing with it would fail outright
		return None
	return None if cint(disabled) else name


def _resolve_print_settings(doc):
	"""Print format and letter head for reprinting a POS Invoice.

	Single source of truth for both reprint buttons ("Print Full Invoice" and
	"Print Selected Items"), so one invoice always prints the same way. Settings
	come from the invoice's *own* POS Profile — the reprint list spans every
	profile, so the cashier's current till is the wrong source:

	- print format: the profile's, then "POS Invoice", then "Standard", skipping
	  any format that is disabled or no longer exists (printview refuses those);
	- letter head: the invoice's, then the profile's.

	A profile deleted after the invoice was posted falls through the chain.
	"""
	profile_format = profile_letter_head = None
	if doc.pos_profile:
		try:
			profile = frappe.get_doc("POS Profile", doc.pos_profile)
		except frappe.exceptions.DoesNotExistError:
			profile = None
		if profile:
			profile_format = profile.print_format
			profile_letter_head = profile.letter_head

	print_format = _usable_print_format(profile_format) or _usable_print_format("POS Invoice") or "Standard"
	letter_head = doc.letter_head or profile_letter_head or ""
	return print_format, letter_head


@frappe.whitelist()
def get_invoice_detail_for_reprint(invoice_name: str):
	doc = frappe.get_doc("POS Invoice", invoice_name)
	frappe.has_permission("POS Invoice", "read", doc, throw=True)

	items = []
	for item in doc.items:
		items.append(
			{
				"name": item.name,
				"item_code": item.item_code,
				"item_name": item.item_name,
				"qty": item.qty,
				"uom": item.uom,
				"rate": item.rate,
				"amount": item.amount,
				"discount_percentage": item.discount_percentage,
				"price_list_rate": item.price_list_rate,
			}
		)

	taxes = []
	for tax in doc.taxes:
		taxes.append(
			{
				"description": tax.description,
				"tax_amount_after_discount_amount": tax.tax_amount_after_discount_amount,
			}
		)

	print_format, print_letter_head = _resolve_print_settings(doc)

	payments = []
	for payment in doc.get("payments", []):
		payments.append(
			{
				"mode_of_payment": payment.mode_of_payment,
				"amount": payment.amount,
			}
		)

	return {
		"doctype": doc.doctype,
		"name": doc.name,
		"customer": doc.customer,
		"customer_name": doc.customer_name,
		"status": doc.status,
		"posting_date": str(doc.posting_date),
		"posting_time": str(doc.posting_time) if doc.posting_time else "",
		"paid_amount": doc.paid_amount,
		"owner": doc.owner,
		"currency": doc.currency,
		"net_total": doc.net_total,
		"grand_total": doc.grand_total,
		"discount_amount": doc.discount_amount,
		"additional_discount_percentage": doc.additional_discount_percentage,
		"total_qty": doc.total_qty,
		"letter_head": doc.letter_head,
		# resolved print settings for "Print Full Invoice" (see _resolve_print_settings)
		"print_format": print_format,
		"print_letter_head": print_letter_head,
		"language": doc.language,
		"is_return": doc.is_return,
		"items": items,
		"taxes": taxes,
		"payments": payments,
	}


def _inject_reprint_banner(html):
	html = html or ""
	lowered = html.lower()
	body_start = lowered.find("<body")
	if body_start != -1:
		body_end = html.find(">", body_start)
		if body_end != -1:
			return html[: body_end + 1] + REPRINT_BANNER + html[body_end + 1 :]
	return REPRINT_BANNER + html


def _log_reprint(invoice_name, doc=None):
	# Unpersisted/stand-in docs (unit fixtures without a name) are not logged.
	if doc is not None and not getattr(doc, "name", None):
		return
	if not frappe.db.exists("POS Invoice", invoice_name):
		return
	frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Info",
			"reference_doctype": "POS Invoice",
			"reference_name": invoice_name,
			"content": f"Reprinted by {frappe.session.user}",
		}
	).insert(ignore_permissions=True)


def _render_reprint_html(doc, invoice_name, print_format, letter_head):
	previous_reprint = frappe.local.form_dict.get("reprint")
	frappe.local.form_dict["reprint"] = 1
	doc.reprint = 1
	try:
		html = frappe.utils.print_utils.get_print(
			doctype="POS Invoice",
			name=invoice_name,
			print_format=print_format,
			doc=doc,
			as_pdf=False,
			no_letterhead=0 if letter_head else 1,
			letterhead=letter_head,
		)
	finally:
		if previous_reprint is None:
			frappe.local.form_dict.pop("reprint", None)
		else:
			frappe.local.form_dict["reprint"] = previous_reprint
	return _inject_reprint_banner(html)


def _cache_reprint_html(invoice_name, selection_key, html):
	# Bind the cache entry to the requesting user: keys are predictable
	# (hash of invoice + selected rows), so possession of a key must not
	# let another user read someone else's cached receipt.
	key = hashlib.sha256((invoice_name + selection_key + frappe.session.user).encode()).hexdigest()
	frappe.cache().set_value(
		f"reprint_parts:{key}",
		{"user": frappe.session.user, "html": html},
		expires_in_sec=600,
	)
	return key


@frappe.whitelist()
def get_partial_print_url(invoice_name: str, selected_items: str):
	try:
		selected_items = json.loads(selected_items)
	except TypeError, ValueError:
		selected_items = None
	if not isinstance(selected_items, list) or not selected_items:
		frappe.throw(_("At least one item must be selected."))

	doc = frappe.get_doc("POS Invoice", invoice_name)
	frappe.has_permission("POS Invoice", "read", doc, throw=True)
	matched_items = [item for item in doc.items if item.name in set(selected_items)]
	if not matched_items:
		frappe.throw(_("No matching items found in the invoice."))

	doc.items = matched_items
	doc.calculate_taxes_and_totals()

	print_format, letter_head = _resolve_print_settings(doc)

	html = _render_reprint_html(doc, invoice_name, print_format, letter_head)
	_log_reprint(invoice_name, doc)

	# Sort the items first so equivalent selections hash to one entry.
	selected_items = sorted(selected_items)
	key = _cache_reprint_html(invoice_name, str(selected_items), html)

	return {"url": f"/api/method/pos_expenses.api.show_partial_print?key={key}"}


@frappe.whitelist()
def get_full_print_url(invoice_name: str):
	"""Render a full reprint and log it; returns a cache URL that auto-prints."""
	doc = frappe.get_doc("POS Invoice", invoice_name)
	frappe.has_permission("POS Invoice", "read", doc, throw=True)

	print_format, letter_head = _resolve_print_settings(doc)
	html = _render_reprint_html(doc, invoice_name, print_format, letter_head)
	_log_reprint(invoice_name, doc)

	key = _cache_reprint_html(invoice_name, "full", html)
	return {"url": f"/api/method/pos_expenses.api.show_partial_print?key={key}"}


@frappe.whitelist(allow_guest=False)
def show_partial_print(key: str):
	cache = frappe.cache().get_value(f"reprint_parts:{key}")
	# Entries written before the user-binding change stored the raw string;
	# treat anything that is not the new dict as expired.
	html = cache.get("html") if isinstance(cache, dict) else None

	if not html or cache.get("user") != frappe.session.user:
		frappe.throw(_("The print preview has expired. Please re-select items and try again."))

	# The preview is served inline and auto-prints; keep it unscriptable
	# and unframable — its HTML is built from print-format output.
	frappe.local.response_headers.set(
		"Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'"
	)
	frappe.local.response_headers.set("X-Frame-Options", "DENY")
	frappe.local.response_headers.set("X-Content-Type-Options", "nosniff")

	full_page = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Print Receipt</title>
<style>@media print {{ body {{ margin: 0; padding: 0; }} }}</style>
<script>window.onload = function() {{ window.print(); }};</script>
</head>
<body>{html}</body>
</html>"""

	frappe.response.update(
		{
			"http_status_code": 200,
			"type": "download",
			"filecontent": full_page,
			"filename": "receipt.html",
			"content_type": "text/html",
			"display_content_as": "inline",
		}
	)
	return
