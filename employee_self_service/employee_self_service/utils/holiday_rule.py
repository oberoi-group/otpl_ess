# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""
Sundays and holidays next to leave and absent days (Amit, 23 December 2026)
==========================================================================

Starts on RULE_START (1 January 2027): it applies to payrolls whose period
ends on or after that date, and only to holidays / leave days from that date.
A December 2026 (or earlier) payroll made or recalculated later, and leave days
before that date, keep the old result (3-working-day window, holidays inside
leave booked as leave). Submitted payrolls and leave already booked are not redone.

1. A Sunday or qualified holiday is paid if the person worked, or was on paid
   leave, on the last working day before it OR on the first working day after it.
2. It is unpaid only if the person was absent, or on Leave Without Pay, on both.
3. Inside approved paid leave a Sunday / holiday is not a leave day: OTPL Leave
   does not book it, and payroll pays it (or not) by rules 1 and 2.
4. People with AL (Worker@Site on an AL line, Field, Business Line AL Rule) keep
   today's booking: a holiday inside their leave still uses up a day of AL.

Payroll applies rules 1-2 in otpl_payroll._calculate_employee; OTPL Leave applies
rule 3 when it books leave. AL earned and the work-on-holiday CL credit keep the
old 3-working-day function (otpl_payroll.holiday_window_qualifies).
"""

from __future__ import unicode_literals

import datetime

import frappe
from frappe.utils import getdate

# First day the rule applies to (holidays and leave days on or after it).
RULE_START = datetime.date(2027, 1, 1)


def rule_applies_to(d):
	"""True if the holiday rule covers date ``d``."""
	return bool(d) and getdate(d) >= RULE_START


def rule_holidays(dates):
	"""The dates in ``dates`` that the holiday rule covers."""
	return {getdate(d) for d in dates if rule_applies_to(d)}


def employee_holiday_dates(employee, from_date, to_date):
	"""Holidays of the employee's holiday list (else the company's default list)
	between the two dates, as a set of dates. The same list payroll uses."""
	emp = frappe.db.get_value("Employee", employee, ["holiday_list", "company"], as_dict=True)
	if not emp:
		return set()
	holiday_list = emp.holiday_list or (
		frappe.db.get_value("Company", emp.company, "default_holiday_list") if emp.company else None)
	if not holiday_list:
		return set()
	return {
		getdate(r[0]) for r in frappe.db.sql(
			"""SELECT holiday_date FROM `tabHoliday`
			   WHERE parent = %s AND holiday_date BETWEEN %s AND %s""",
			(holiday_list, getdate(from_date), getdate(to_date)))
	}


def employee_has_al(employee):
	"""True for the people whose leave booking stays as it is (rule 4): Field
	staff, Worker@Site on an AL-eligible Business Line with an AL balance row,
	and Business Line AL Rule employees. Mirrors al_enabled / field_al_enabled /
	rule_al_enabled in OTPL Payroll."""
	from employee_self_service.employee_self_service.utils import al_policy

	fields = ["staff_type", "location"]
	for f in ("business_vertical", "external_business_vertical"):
		if frappe.db.has_column("Employee", f):
			fields.append(f)
	emp = frappe.db.get_value("Employee", employee, fields, as_dict=True)
	if not emp:
		return False
	if emp.staff_type == "Field":
		return True
	if emp.staff_type == "Worker" and emp.location == "Site":
		line = al_policy.employee_business_line(emp)
		return bool(
			line
			and frappe.db.exists("OTPL Employee Leave Balance", {"employee": employee})
			and frappe.db.has_column("Business Line", "al_eligible")
			and frappe.db.get_value("Business Line", line, "al_eligible"))
	if emp.location != "Site" and al_policy.is_al_rule_employee(employee):
		return True
	return False


def leave_holidays_to_skip(employee, from_date, to_date):
	"""Holidays OTPL Leave must not book as leave for this employee between the
	two dates: the employee's holidays from RULE_START on, or an empty set if
	the employee has AL. Holidays before RULE_START are booked as before."""
	if not (employee and from_date and to_date) or getdate(to_date) < RULE_START:
		return set()
	if employee_has_al(employee):
		return set()
	return rule_holidays(employee_holiday_dates(employee, max(getdate(from_date), RULE_START), to_date))
