import frappe
import requests
from urllib.parse import urlparse

from employee_self_service.api import LOCATION_FEED_ROLES, locations

FEED_PATH = "/api/method/employee_self_service.api.locations"

# The two ERPs shown on the map: (label, base URL, company that marks this site as that ERP)
SOURCES = [
    ("Oberoi", "https://erp.oberoithermit.com", "Oberoi Thermit Pvt. Ltd."),
    ("Tranzrail", "https://erp.tranzrail.co.in", "Tranz Rail Solutions LLP"),
]


def _host(url):
    return (urlparse(url if "://" in (url or "") else "https://" + (url or "")).hostname or "").lower()


def _local_label():
    """Which of SOURCES this site is, or None (e.g. Winamore).

    Matched by host first, then by company, so the copies on clone sites
    still read their own data from their own database.
    """
    own_host = _host(frappe.utils.get_url())
    for label, url, _company in SOURCES:
        if _host(url) == own_host:
            return label
    for label, _url, company in SOURCES:
        if frappe.db.exists("Company", company):
            return label
    return None


def _sync_settings_for(url):
    """Enabled ERP Sync Settings record whose ERP URL is on the same host."""
    for row in frappe.get_all("ERP Sync Settings", filters={"enabled": 1}, fields=["name", "erp_url"]):
        if _host(row.erp_url) == _host(url):
            return frappe.get_doc("ERP Sync Settings", row.name)
    return None


def _fetch(label, url, date, local_label):
    """Feed data for one ERP: in-process for this site, token-authenticated HTTP for the other."""
    if label == local_label:
        return locations(date)

    settings = _sync_settings_for(url)
    if not settings:
        frappe.log_error(
            title="India Map - no ERP Sync Settings for {0}".format(url),
            message="Add an enabled ERP Sync Settings record for {0} so the map can read its check-ins.".format(url),
        )
        return None

    resp = requests.get(
        url.rstrip("/") + FEED_PATH,
        params={"date": date},
        headers={
            "Authorization": "token {0}:{1}".format(settings.api_key, settings.get_password("api_secret")),
            "Accept": "application/json",
        },
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("message", {})


@frappe.whitelist()
def get_map_markers(date=None):
    """Fetch employee check-in locations from both ERP servers and return combined data.

    Returns a dict:
        markers          – list of check-in records with location + extra fields
        total_active_employees – active headcount across OTPL + TRANZ
        employee_list    – all active employees (for search dropdown)
    """
    frappe.only_for(LOCATION_FEED_ROLES)

    if not date:
        date = frappe.utils.today()

    local_label = _local_label()

    markers = []
    total_active = 0
    employee_list = []
    ntle_oberoi = 0
    ntle_tranzrail = 0

    for source_label, url, _company in SOURCES:
        try:
            message = _fetch(source_label, url, date, local_label)
            if message is None:
                continue

            # Support old format (plain list) and new format (dict with metadata)
            if isinstance(message, list):
                records = message
                active_count = 0
                emp_list = []
            else:
                records = message.get("records", message.get("checkins", []))
                active_count = message.get("total_active_employees", 0)
                emp_list = message.get("employee_list", [])

            total_active += active_count

            ntle = message.get("ntle_count", 0) if isinstance(message, dict) else 0
            if source_label == "Oberoi":
                ntle_oberoi = ntle
            else:
                ntle_tranzrail = ntle

            for emp in emp_list:
                employee_list.append({
                    "employee": emp.get("employee", ""),
                    "employee_name": emp.get("employee_name", ""),
                    "company": emp.get("company", source_label),
                })

            for record in records:
                location = record.get("location", "")
                if not location or "," not in location:
                    continue

                parts = location.split(",")
                try:
                    lat = float(parts[0].strip())
                    lng = float(parts[1].strip())
                except (ValueError, IndexError):
                    continue

                markers.append({
                    "latitude": lat,
                    "longitude": lng,
                    "employee": record.get("employee", ""),
                    "employee_name": record.get("employee_name", ""),
                    "time": record.get("time", ""),
                    "source": source_label,
                    "company": record.get("company", source_label),
                    "address": record.get("address", ""),
                    "business_vertical": record.get("business_vertical", ""),
                    "sales_order": record.get("sales_order", ""),
                    "log_type": record.get("log_type", ""),
                })
        except Exception:
            frappe.log_error(
                title=f"India Map - Failed to fetch from {url}",
                message=frappe.get_traceback(),
            )

    return {
        "markers": markers,
        "total_active_employees": total_active,
        "employee_list": employee_list,
        "ntle_oberoi": ntle_oberoi,
        "ntle_tranzrail": ntle_tranzrail,
    }
