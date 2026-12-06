# -*- coding: utf-8 -*-
"""Business Line AL Rules start on 1 December 2026: November 2026 payroll, leave
and holidays stay on the old CL rule. Sets Employee Self Service Settings >
AL Rules Effective From once, only if it is still blank."""
from __future__ import unicode_literals

import frappe

EFFECTIVE_FROM = "2026-12-01"


def execute():
	frappe.reload_doc("employee_self_service", "doctype", "employee_self_service_settings")
	settings = "Employee Self Service Settings"
	if not frappe.db.get_single_value(settings, "al_rules_effective_from"):
		frappe.db.set_value(settings, settings, "al_rules_effective_from", EFFECTIVE_FROM)
