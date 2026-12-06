# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""One-off: rebuild EMP/0089's attendance for 2026-11-07.

That day was covered by an approved Travelling CL (TCL00049), but the check-out
was punched from the Noida office (in-location, no approval needed), so it was
judged on its real time (16:12) and flagged extra early exit (ATT-191700). The
attendance was built before daily_attendance.is_travelling_cl_checkout existed;
this re-runs the day so the stored record takes the check-out as the
location's office closing time.
"""

from __future__ import unicode_literals

import frappe

EMPLOYEE = "EMP/0089"
DATE = "2026-11-07"


def execute():
	if not frappe.db.exists("Employee", EMPLOYEE):
		return

	from employee_self_service.employee_self_service.doctype.travelling_cl.travelling_cl import (
		has_approved_travelling_cl,
	)
	if not has_approved_travelling_cl(EMPLOYEE, DATE):
		print("{0} {1}: no approved Travelling CL, attendance left as is.".format(EMPLOYEE, DATE))
		return

	from employee_self_service.employee_self_service.utils.rerun_attendance import (
		rerun_attendance_for_employee_date,
	)
	result = rerun_attendance_for_employee_date(EMPLOYEE, DATE)
	frappe.db.commit()
	print("{0} {1}: attendance re-run -> {2}".format(EMPLOYEE, DATE, result))
