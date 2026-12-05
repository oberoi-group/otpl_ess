# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""One-off: rebuild EMP/00575's attendance for 2026-11-29.

His only check-in that day (EMP-CKIN-11-2026-007503) needed approval. The
nightly job marked the day Present while it was still pending (Field staff
attendance counted any check-in), and the manager rejected it afterwards, which
did not rebuild the day. Both gaps are fixed in code; this re-runs the day so
the stored record drops the rejected punch (Present -> Absent).
"""

from __future__ import unicode_literals

import frappe

EMPLOYEE = "EMP/00575"
DATE = "2026-11-29"


def execute():
	if not frappe.db.exists("Employee", EMPLOYEE):
		return

	checkins = frappe.db.sql("""
		SELECT IFNULL(rejected, 0) AS rejected
		FROM `tabEmployee Checkin`
		WHERE employee = %s AND DATE(time) = %s
	""", (EMPLOYEE, DATE), as_dict=True)
	if not checkins or any(not c.rejected for c in checkins):
		print("{0} {1}: day has a valid check-in, attendance left as is.".format(EMPLOYEE, DATE))
		return

	from employee_self_service.employee_self_service.utils.rerun_attendance import (
		rerun_attendance_for_employee_date,
	)
	result = rerun_attendance_for_employee_date(EMPLOYEE, DATE)
	frappe.db.commit()
	print("{0} {1}: attendance re-run -> {2}".format(EMPLOYEE, DATE, result))
