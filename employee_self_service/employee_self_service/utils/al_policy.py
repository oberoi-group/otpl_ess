# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""Annual Leave (AL) policy outside Site, and the AL ledger.

Who earns AL
------------
* Worker @ Site: unchanged. The Business Line's ``al_eligible`` tick plus an
  OTPL Employee Leave Balance row (see otpl_payroll).
* Field staff: unchanged. Always earn AL and forfeit it on any leave.
* Everyone else outside Site ("rule AL"): enabled when the employee's
  Business Line has a row in its "AL Rules" table (``al_rules``, child
  ``Business Line AL Rule``) matching their Location AND Staff Type.

A rule-AL employee earns AL, not CL, for working a qualifying holiday
(Present = 1, Half Day = 0.5), so the work-on-holiday CL credit job skips
them. Their approved leave is paid from AL first, then from CL.

AL ledger
---------
Every movement of an AL balance is written to ``OTPL AL Ledger Entry`` with a
running ``balance_after``, so the balance has a history. The live balance stays
on OTPL Employee Leave Balance, which payroll reads.
"""

from __future__ import unicode_literals

import frappe
from frappe.utils import flt, getdate, nowdate

AL_RULE_TABLE = "Business Line AL Rule"
AL_LEDGER = "OTPL AL Ledger Entry"
AL_BALANCE = "OTPL Employee Leave Balance"

# Site keeps the Business Line "AL Eligible" rule; Field keeps its own rule.
RULE_EXCLUDED_LOCATIONS = ("Site",)
RULE_EXCLUDED_STAFF_TYPES = ("Field",)


# ---------------------------------------------------------------------------
# Start date: Employee Self Service Settings > AL Rules Effective From
# ---------------------------------------------------------------------------
def al_rules_effective_from():
	"""The date Business Line AL Rules start to apply, or None (apply at once)."""
	settings = "Employee Self Service Settings"
	if not frappe.get_meta(settings).has_field("al_rules_effective_from"):
		return None
	value = frappe.db.get_single_value(settings, "al_rules_effective_from")
	return getdate(value) if value else None


def al_rule_active_on(date):
	"""True if AL Rules apply on ``date`` (on or after the effective date)."""
	start = al_rules_effective_from()
	return not start or getdate(date) >= start


# ---------------------------------------------------------------------------
# Who is AL-enabled by rule (the AL Rules table itself, and its validation,
# live on the Business Line doctype in oberoi_thermit_custom_report)
# ---------------------------------------------------------------------------
def get_al_rules():
	"""Set of (business_line, location, staff_type) that enable AL."""
	if not frappe.db.table_exists(AL_RULE_TABLE):
		return set()
	rows = frappe.db.sql(
		"""SELECT parent, location, staff_type FROM `tab{0}`
		   WHERE parenttype = 'Business Line' AND parentfield = 'al_rules'""".format(AL_RULE_TABLE)
	)
	return {(r[0], r[1], r[2]) for r in rows if r[0] and r[1] and r[2]}


def matches_al_rule(business_line, location, staff_type, rules=None):
	"""True if this Business Line + Location + Staff Type earns AL by rule."""
	if not (business_line and location and staff_type):
		return False
	if location in RULE_EXCLUDED_LOCATIONS or staff_type in RULE_EXCLUDED_STAFF_TYPES:
		return False
	if rules is None:
		rules = get_al_rules()
	return (business_line, location, staff_type) in rules


def employee_business_line(emp):
	"""An employee's Business Line: their own business_vertical, else
	external_business_vertical (the same source OTPL Payroll and OTPL Leave use)."""
	return (emp.get("business_vertical") or "").strip() or \
		(emp.get("external_business_vertical") or "").strip() or None


def is_al_rule_employee(employee, rules=None):
	"""True if ``employee`` earns AL through a Business Line AL Rule."""
	if not employee:
		return False
	fields = ["location", "staff_type"]
	for f in ("business_vertical", "external_business_vertical"):
		if frappe.db.has_column("Employee", f):
			fields.append(f)
	emp = frappe.db.get_value("Employee", employee, fields, as_dict=True)
	if not emp:
		return False
	return matches_al_rule(employee_business_line(emp), emp.location, emp.staff_type, rules)


# ---------------------------------------------------------------------------
# AL balance available when booking leave (OTPL Leave)
# ---------------------------------------------------------------------------
def al_available_for_booking(employee, exclude_otpl_leave=None):
	"""AL still free to pay leave that is being booked now.

	The balance on OTPL Employee Leave Balance is as on the last submitted
	payroll's To Date. Every AL day already booked on an approved OTPL Leave
	after that date will be paid at the next payroll, so it is reserved first."""
	bal = frappe.db.get_value(AL_BALANCE, {"employee": employee},
	                          ["al_balance", "as_on_date"], as_dict=True)
	if not bal:
		return 0.0
	since = getdate(bal.as_on_date) if bal.as_on_date else None
	reserved = 0
	for name, dates in _approved_al_leaves(employee):
		if name == exclude_otpl_leave:
			continue
		reserved += sum(1 for d in parse_al_dates(dates) if not since or d > since)
	return max(flt(bal.al_balance) - reserved, 0.0)


# ---------------------------------------------------------------------------
# AL days on OTPL Leave (no Leave Application)
# ---------------------------------------------------------------------------
# A day paid from AL is booked on the OTPL Leave only (fields al_dates /
# al_days): AL is not an ERPNext leave type, so there is no Leave Application
# and no Leave Ledger Entry. Attendance for the day is marked "On Leave" from
# the OTPL Leave directly, and payroll reads the dates from it.
def parse_al_dates(value):
	return [getdate(d.strip()) for d in (value or "").split(",") if d.strip()]


def format_al_dates(dates):
	return ", ".join(str(getdate(d)) for d in sorted(dates))


def _approved_al_leaves(employee):
	if not frappe.db.has_column("OTPL Leave", "al_dates"):
		return []
	return frappe.db.sql(
		"""SELECT name, al_dates FROM `tabOTPL Leave`
		   WHERE employee = %s AND status = 'Approved' AND COALESCE(al_days, 0) > 0""",
		employee,
	)


def al_leave_on(employee, date):
	"""The approved OTPL Leave that books ``date`` as an AL day, or None."""
	date = getdate(date)
	if not frappe.db.has_column("OTPL Leave", "al_dates"):
		return None
	rows = frappe.db.sql(
		"""SELECT name, al_dates FROM `tabOTPL Leave`
		   WHERE employee = %s AND status = 'Approved' AND COALESCE(al_days, 0) > 0
		     AND approved_from_date <= %s AND approved_to_date >= %s""",
		(employee, date, date),
	)
	for name, dates in rows:
		if date in parse_al_dates(dates):
			return name
	return None


def create_al_attendance(employee, date, otpl_leave):
	"""Mark ``date`` On Leave for an AL day. ERPNext's Attendance.validate
	refuses "On Leave" without a Leave Application (check_leave_record), and an
	AL day deliberately has none, so that one check is switched off for this
	document only; the OTPL Leave is the leave record. Returns the Attendance
	name, or None if the day already has submitted attendance."""
	date = getdate(date)
	if frappe.db.exists("Attendance", {"employee": employee, "attendance_date": date, "docstatus": 1}):
		return None
	att = frappe.get_doc({
		"doctype": "Attendance",
		"employee": employee,
		"attendance_date": date,
		"status": "On Leave",
		"company": frappe.db.get_value("Employee", employee, "company"),
	})
	if att.meta.has_field("remarks"):
		att.remarks = "Annual Leave (AL) - OTPL Leave {0}".format(otpl_leave)
	att.check_leave_record = lambda: None
	att.flags.ignore_permissions = True
	att.insert(ignore_permissions=True)
	att.submit()
	return att.name


# ---------------------------------------------------------------------------
# AL ledger
# ---------------------------------------------------------------------------
def ledger_balance(employee):
	"""Running AL balance per the ledger (last live entry), or None if the
	employee has no ledger history yet."""
	if not frappe.db.table_exists(AL_LEDGER):
		return None
	row = frappe.db.sql(
		"""SELECT balance_after FROM `tab{0}`
		   WHERE employee = %s AND is_cancelled = 0
		   ORDER BY posting_date DESC, creation DESC, name DESC LIMIT 1""".format(AL_LEDGER),
		employee,
	)
	return flt(row[0][0]) if row else None


def post_al_entry(employee, entry_type, al, posting_date, balance_after,
                  reference_doctype=None, reference_name=None,
                  period_from=None, period_to=None, remarks=None):
	doc = frappe.get_doc({
		"doctype": AL_LEDGER,
		"employee": employee,
		"posting_date": getdate(posting_date or nowdate()),
		"entry_type": entry_type,
		"al": flt(al, 2),
		"balance_after": flt(balance_after, 2),
		"reference_doctype": reference_doctype,
		"reference_name": reference_name,
		"period_from": period_from,
		"period_to": period_to,
		"remarks": remarks,
	})
	doc.flags.ignore_permissions = True
	doc.flags.ignore_links = True
	doc.insert(ignore_permissions=True)
	return doc.name


def sync_opening(employee, opening, posting_date, reference_doctype=None,
                 reference_name=None, remarks=None):
	"""Make the ledger's running balance equal ``opening`` before new movements
	are posted: an Opening entry for an employee with no history, else an
	Adjustment for any gap (e.g. the balance was edited by hand)."""
	current = ledger_balance(employee)
	opening = flt(opening, 2)
	if current is None:
		post_al_entry(employee, "Opening", opening, posting_date, opening,
		              reference_doctype, reference_name,
		              remarks=remarks or "AL balance brought forward when the ledger started")
		return opening
	gap = flt(opening - current, 2)
	if gap:
		post_al_entry(employee, "Adjustment", gap, posting_date, opening,
		              reference_doctype, reference_name,
		              remarks=remarks or "Ledger brought in line with OTPL Employee Leave Balance "
		                                 "(balance changed outside payroll)")
	return opening


def post_payroll_movements(payroll, row, opening, generated, consumed, closing,
                           generated_on=None, al_mode=None):
	"""Post one payroll row's AL movements: Generated (+), Consumed (−), and a
	Forfeited / Adjustment entry for anything else that moved the balance to
	``closing`` (Field staff forfeiture, or AL switched off)."""
	emp = row.employee
	common = dict(reference_doctype="OTPL Payroll", reference_name=payroll.name,
	              period_from=payroll.from_date, period_to=payroll.to_date)
	bal = sync_opening(emp, opening, payroll.from_date, "OTPL Payroll", payroll.name)

	generated, consumed, closing = flt(generated, 2), flt(consumed, 2), flt(closing, 2)
	if generated:
		bal = flt(bal + generated, 2)
		post_al_entry(emp, "Generated", generated, payroll.to_date, bal,
		              remarks=("Qualifying holidays: " + generated_on) if generated_on
		              else "AL earned in the payroll period", **common)
	if consumed:
		bal = flt(bal - consumed, 2)
		post_al_entry(emp, "Consumed", -consumed, payroll.to_date, bal,
		              remarks="Approved leave paid from AL", **common)
	rest = flt(closing - bal, 2)
	if rest:
		if al_mode == "Field" and rest < 0:
			entry_type, remark = "Forfeited", "Field staff: unused AL forfeited because leave was taken in the period"
		else:
			entry_type, remark = "Adjustment", (
				"AL not enabled for this employee in this payroll; balance set to closing"
				if not al_mode else "Balance set to the payroll's Closing AL")
		post_al_entry(emp, entry_type, rest, payroll.to_date, closing, remarks=remark, **common)


def cancel_payroll_movements(payroll_name):
	"""Mark every AL movement a payroll posted as cancelled.

	Only the movements carry the payroll period (period_from). The Opening /
	Adjustment written by ``sync_opening`` describes the balance BEFORE the
	payroll, which cancelling restores, so it stays live."""
	if not frappe.db.table_exists(AL_LEDGER):
		return
	frappe.db.sql(
		"""UPDATE `tab{0}` SET is_cancelled = 1
		   WHERE reference_doctype = 'OTPL Payroll' AND reference_name = %s
		     AND period_from IS NOT NULL""".format(AL_LEDGER),
		payroll_name,
	)
