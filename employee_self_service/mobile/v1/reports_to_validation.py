import frappe
from frappe.utils import cint


def update_reports_to(employee_name, report_to, external,log_doc=None):
    """Update the reporting manager for an employee.

    Args:
        employee_name: Employee document name
        report_to: Name of the new reporting manager
        external: Whether the reporting manager is external (1) or internal (0)
    """
    if not report_to:
        return

    report_to_change = False
    employee_doc = frappe.get_doc("Employee", employee_name)

    if cint(external) == 1:
        if not employee_doc.external_report_to == report_to:
            employee_doc.external_report_to = report_to
            employee_doc.reports_to = None
            employee_doc.external_reporting_manager = 1
            report_to_change = True
    else:
        if not employee_doc.reports_to == report_to:
            employee_doc.reports_to = report_to
            employee_doc.external_report_to = None
            employee_doc.external_reporting_manager = 0
            report_to_change = True

    if report_to_change:
        employee_doc.save(ignore_permissions=True)
        if log_doc:
            log_doc.reports_to = report_to
            log_doc.reports_to_change = 1
            if cint(external) == 1:
                log_doc.reports_to_name = frappe.db.get_value("Employee Pull", report_to, "employee_name")
            else:
                log_doc.reports_to_name = frappe.db.get_value("Employee", report_to, "employee_name")

            log_doc.save(ignore_permissions=True)

def reports_to_debug_context(employee_name, report_to, external, request_data=None):
    """Text for the Error Log when a check-in / reports_to change fails.

    Records what the app sent (the selected team leader included) and the tree
    position (lft / rgt) of the employee, their current manager and the selected
    team leader, so tree errors such as "Item cannot be added to its own
    descendents" can be traced. Read-only and never raises.
    """
    lines = []
    try:
        lines.append("User: {0}".format(frappe.session.user))
        for key, value in (request_data or {}).items():
            lines.append("{0}: {1}".format(key, value))
        lines.append("Selected report_to: {0} (external={1})".format(report_to, external))

        fields = ["name", "employee_name", "reports_to", "external_report_to",
                  "is_team_leader", "temp_tl", "sales_order", "lft", "rgt"]
        emp = frappe.db.get_value("Employee", employee_name, fields, as_dict=True) if employee_name else None
        lines.append("Employee: {0}".format(emp))
        if emp and emp.reports_to:
            lines.append("Current manager: {0}".format(
                frappe.db.get_value("Employee", emp.reports_to, fields, as_dict=True)))

        if report_to and cint(external) != 1:
            tl = frappe.db.get_value("Employee", report_to, fields, as_dict=True)
            lines.append("Selected team leader: {0}".format(tl))
            if tl and tl.lft is not None and tl.rgt is not None:
                # Same query as frappe's validate_loop: everyone whose range contains the TL's range.
                containing = frappe.db.sql_list(
                    "SELECT name FROM `tabEmployee` WHERE lft <= %s AND rgt >= %s",
                    (tl.lft, tl.rgt))
                lines.append("Employee's range contains the selected team leader (loop error): {0}".format(
                    employee_name in containing))
                same_range = frappe.db.sql_list(
                    "SELECT name FROM `tabEmployee` WHERE lft = %s AND rgt = %s",
                    (tl.lft, tl.rgt))
                lines.append("Employees sharing the team leader's exact lft/rgt: {0}".format(same_range))
    except Exception as e:
        lines.append("Could not collect debug context: {0}".format(e))
    return "\n".join(lines)
