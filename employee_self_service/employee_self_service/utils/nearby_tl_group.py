# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""Business Line groups for Near By Team Leader check-in.

Business Line.nearby_tl_group is a number. Business Lines with the same number
form one group (e.g. ATW and PAUT both 2). When an employee looks for nearby
team leaders, they are offered leaders whose Business Line is in their group,
and never leaders of another group.

No group defined means available to all:
  * an employee whose Business Line has no group (0 / blank), or who has no
    Business Line, is offered every nearby team leader;
  * a team leader whose Business Line has no group (or is blank / not a
    Business Line) is offered to every employee.
"""

from __future__ import unicode_literals

import frappe
from frappe.utils import cint


def checkin_business_line(emp):
	"""The Business Line stamped on a check-in: external_business_vertical when
	set, else business_vertical (same rule as otpl_attendance.fetch_employee_details)."""
	return (emp.get("external_business_vertical") or "").strip() or \
		(emp.get("business_vertical") or "").strip() or None


def _has_field():
	return frappe.db.has_column("Business Line", "nearby_tl_group")


def allowed_business_lines(business_line):
	"""Business Lines whose team leaders this Business Line may pick, or None
	when there is no restriction (no Business Line, or it has no group)."""
	if not business_line or not _has_field():
		return None
	group = cint(frappe.db.get_value("Business Line", business_line, "nearby_tl_group"))
	if not group:
		return None
	return {r.name for r in frappe.get_all("Business Line", filters={"nearby_tl_group": group})}


def grouped_business_lines():
	"""Names of every Business Line that has a group."""
	if not _has_field():
		return set()
	return {r[0] for r in frappe.db.sql(
		"SELECT name FROM `tabBusiness Line` WHERE COALESCE(nearby_tl_group, 0) > 0")}


def leader_allowed(leader_business_line, allowed, grouped):
	"""May a team leader on ``leader_business_line`` be offered?

	``allowed`` is the employee's group (None = employee has no group: every
	leader). A leader whose Business Line has no group - or is blank / not a
	Business Line, e.g. "ALL" on an Employee Pull - is offered to everyone."""
	if allowed is None:
		return True
	return leader_business_line in allowed or leader_business_line not in grouped


def internal_leader_business_lines(employees):
	"""{employee: Business Line} for internal team leaders (Employee)."""
	if not employees:
		return {}
	rows = frappe.db.sql(
		"""SELECT name, business_vertical, external_business_vertical
		   FROM `tabEmployee` WHERE name IN %s""",
		(tuple(employees),), as_dict=True)
	return {r.name: checkin_business_line(r) for r in rows}


def external_leader_business_lines(employees):
	"""{employee pull: Business Line} for external team leaders (Employee Pull)."""
	if not employees:
		return {}
	rows = frappe.db.sql(
		"""SELECT name, business_line FROM `tabEmployee Pull` WHERE name IN %s""",
		(tuple(employees),), as_dict=True)
	return {r.name: (r.business_line or "").strip() or None for r in rows}
