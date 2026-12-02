# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""Forced Leave on the Employee master: the company sent the employee home.

Ticking Employee.forced_leave requires a From and To date
(forced_leave_from_date / forced_leave_to_date). For every working day in that
range:
  * the daily attendance job (and any re-run) marks the day Present with
    Attendance.forced_leave set - salary is paid; check-ins are not considered;
  * check-in is blocked (Employee Checkin validate, dashboard message);
  * OTPL Payroll pays no TA/DA for the day and earns no AL from it.
After the To date nothing more is marked, even if the box is still ticked.
Holidays are skipped, as before.
"""

from __future__ import unicode_literals

import frappe
from frappe import _
from frappe.utils import cint, getdate

FORCED_LEAVE_MESSAGE = "You are on Forced Leave. Check-in is not required: attendance is marked automatically."


def _has_fields():
	return (frappe.db.has_column("Employee", "forced_leave")
	        and frappe.db.has_column("Employee", "forced_leave_from_date"))


def forced_leave_active(employee, date):
	"""True when ``employee`` is on Forced Leave on ``date``: the box is ticked
	and the date falls within its From / To range."""
	if not employee or not _has_fields():
		return False
	emp = frappe.db.get_value(
		"Employee", employee,
		["forced_leave", "forced_leave_from_date", "forced_leave_to_date"], as_dict=True)
	return in_forced_leave(emp, date)


def in_forced_leave(emp, date):
	"""Same check on an Employee row that already carries the three fields."""
	if not emp or not cint(emp.get("forced_leave")):
		return False
	start, end = emp.get("forced_leave_from_date"), emp.get("forced_leave_to_date")
	if not (start and end):
		return False
	return getdate(start) <= getdate(date) <= getdate(end)


def validate_employee(doc, method=None):
	"""Employee validate hook: a ticked Forced Leave needs its date range."""
	if not cint(doc.get("forced_leave")):
		return
	if not doc.get("forced_leave_from_date") or not doc.get("forced_leave_to_date"):
		frappe.throw(_("Forced Leave From Date and To Date are mandatory when Forced Leave is ticked."))
	if getdate(doc.forced_leave_from_date) > getdate(doc.forced_leave_to_date):
		frappe.throw(_("Forced Leave From Date cannot be after its To Date."))


def validate_checkin(doc, method=None):
	"""Employee Checkin validate hook: no check-in while on Forced Leave."""
	if doc.get("employee") and doc.get("time") and forced_leave_active(doc.employee, doc.time):
		frappe.throw(_(FORCED_LEAVE_MESSAGE))
