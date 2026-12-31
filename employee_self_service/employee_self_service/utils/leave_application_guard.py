# -*- coding: utf-8 -*-
"""Leave Applications are made only by OTPL Leave.

An approved OTPL Leave creates (and submits) its Leave Applications itself, in
the name of whoever approved it — see OTPL Leave.make_leave_application, which
sets ``flags.from_otpl_leave``. Every rule the business relies on (duplicate
dates, CL/AL policy, Forced Leave, half-day / OT handling, cancel roll-back)
lives on OTPL Leave, so a Leave Application made any other way — Desk, REST,
the old mobile v0 API — bypasses all of it.

Only System Manager may still create or submit one directly (back-office
corrections such as LWP entries).
"""
from __future__ import unicode_literals

import frappe
from frappe import _


def _allowed(doc):
	if doc.flags.get("from_otpl_leave"):
		return True
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_test:
		return True
	return "System Manager" in frappe.get_roles()


def block_direct_creation(doc, method=None):
	"""before_insert / before_submit hook on Leave Application."""
	if _allowed(doc):
		return
	frappe.throw(
		_("Leave Application cannot be created directly. Apply an OTPL Leave instead: "
		  "when it is approved, its Leave Application is created automatically."),
		title=_("Not Allowed"),
	)
