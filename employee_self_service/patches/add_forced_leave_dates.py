# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""Forced Leave From / To dates on Employee (mandatory when Forced Leave is
ticked; see utils/forced_leave.py). No employee was ticked when this was
added, so there is nothing to back-fill."""

from __future__ import unicode_literals

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

DESC = ("Mandatory when Forced Leave is ticked. Attendance is auto-marked Present (no check-in, "
        "no TA/DA, no AL) only between From and To; nothing is marked after the To date.")


def execute():
	create_custom_fields({"Employee": [
		{"fieldname": "forced_leave_from_date", "label": "Forced Leave From Date", "fieldtype": "Date",
		 "insert_after": "forced_leave", "depends_on": "eval:doc.forced_leave", "description": DESC},
		{"fieldname": "forced_leave_to_date", "label": "Forced Leave To Date", "fieldtype": "Date",
		 "insert_after": "forced_leave_from_date", "depends_on": "eval:doc.forced_leave", "description": DESC},
	]}, update=True)
	frappe.db.set_value("Custom Field", {"dt": "Employee", "fieldname": "forced_leave"}, "description",
		"Sent home by the company. Between Forced Leave From and To dates the daily attendance job marks "
		"each non-holiday day Present (Forced Leave) automatically and check-in is blocked: salary is "
		"paid; TA/DA and AL are not.")
