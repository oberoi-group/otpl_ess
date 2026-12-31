import frappe


def execute():
    """Turn off the guest "Location" Server Script (/api/method/locations).

    It gave anyone on the internet today's punch-ins with GPS. The India Map
    now reads employee_self_service.api.locations with a login instead.
    Does nothing on sites that don't have it.
    """
    scripts = frappe.get_all(
        "Server Script",
        filters={"script_type": "API", "api_method": "locations", "disabled": 0},
    )
    for row in scripts:
        frappe.db.set_value("Server Script", row.name, "disabled", 1)
    if scripts:
        frappe.clear_cache()
