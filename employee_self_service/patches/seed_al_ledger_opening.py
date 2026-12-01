# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""Start the AL ledger (OTPL AL Ledger Entry): one Opening entry per existing
OTPL Employee Leave Balance row, dated on that row's As On date, so every later
payroll movement has a running balance to build on. Idempotent: an employee
who already has ledger entries is skipped."""

from __future__ import unicode_literals

import frappe
from frappe.utils import flt, getdate, nowdate


def execute():
	frappe.reload_doc("employee_self_service", "doctype", "otpl_al_ledger_entry")

	balances = frappe.get_all("OTPL Employee Leave Balance",
	                          fields=["employee", "al_balance", "as_on_date"])
	for b in balances:
		if frappe.db.exists("OTPL AL Ledger Entry", {"employee": b.employee}):
			continue
		if not frappe.db.exists("Employee", b.employee):
			continue
		doc = frappe.get_doc({
			"doctype": "OTPL AL Ledger Entry",
			"employee": b.employee,
			"posting_date": getdate(b.as_on_date or nowdate()),
			"entry_type": "Opening",
			"al": flt(b.al_balance, 2),
			"balance_after": flt(b.al_balance, 2),
			"reference_doctype": "OTPL Employee Leave Balance",
			"reference_name": b.employee,
			"remarks": "AL balance when the AL ledger started",
		})
		doc.flags.ignore_permissions = True
		doc.insert(ignore_permissions=True)
