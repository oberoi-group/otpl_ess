import frappe
import json
import math
import requests
from frappe import _


def after_employee_checkin_insert(doc, method):
    # Validate Worker check-in/check-out with time adjustments
    from employee_self_service.employee_self_service.utils.worker_attendance import validate_worker_checkin
    if doc.auto_created_entry == 1:
        fetch_employee_details(doc)
        doc.save(ignore_permissions=True)
        return
    is_valid, message, adjusted_time = validate_worker_checkin(doc.employee, doc.log_type, doc.time)

    if not is_valid:
        # Delete the checkin if not valid
        frappe.db.delete("Employee Checkin", {"name": doc.name})
        frappe.db.commit()
        frappe.throw(message)

    # Adjust time if needed
    if adjusted_time and adjusted_time != doc.time:
        doc.time = adjusted_time
        doc.save(ignore_permissions=True)
        frappe.msgprint(message, alert=True, indicator="orange")

    if doc.reason or doc.today_work:
        doc.approval_required = 1
        doc.manager = frappe.db.get_value("Employee", doc.requested_from, "user_id")
        doc.save(ignore_permissions=True)


    # Sync to remote ERPs as Leader Location if employee is team leader
    distance_validation(doc)
    fetch_employee_details(doc)
    validate_site_checkin_radius(doc)
    sync_leader_location_to_remote(doc)
    if not doc.employee_location == "Site" and doc.sales_order:
        doc.approval_required = 1
        doc.non_site_checkin_approver = 1
        doc.manager = frappe.db.get_value("Employee",doc.reports_to,"user_id")
    doc.save(ignore_permissions=True)

    # Travelling-CL gate: an enabled staff type may only punch OUT OF LOCATION
    # (approval_required) when a travelling request has been applied.
    enforce_travelling_cl_gate(doc)


def enforce_travelling_cl_gate(doc):
    """Block an out-of-location check-in / check-out by a travelling-enabled staff
    type when no Travelling CL has been applied for that date.

    Rules:
      * Only applies to OUT-OF-LOCATION punches (approval_required set above).
      * Only to staff types listed in the punch location's ESS Location
        "Travelling Enabled Staff Types".
      * Site Workers are exempt — they already have travelling activated.
      * "Applied" means a Pending or Approved Travelling CL covers the punch date;
        the manager still approves the request (and then the punch) separately.

    If the gate fails the just-inserted checkin is deleted and an error is raised,
    so the app cannot record an out-of-location punch without a travelling request.
    """
    from frappe.utils import getdate
    from employee_self_service.employee_self_service.doctype.travelling_cl.travelling_cl import (
        has_active_travelling_cl,
        is_travel_enabled_staff_type,
    )

    if not doc.get("approval_required"):
        return

    # Site Workers already have travelling activated — never gated.
    if doc.get("employee_location") == "Site" and doc.get("staff_type") == "Worker":
        return

    if not is_travel_enabled_staff_type(doc.get("employee_location"), doc.get("staff_type")):
        return

    punch_date = getdate(doc.time)
    if has_active_travelling_cl(doc.employee, punch_date):
        return

    frappe.db.delete("Employee Checkin", {"name": doc.name})
    frappe.db.commit()
    frappe.throw(
        _("Out-of-location check-in / check-out is not allowed without an applied Travelling CL. "
          "Please raise a Travelling CL for {0} first.").format(punch_date)
    )


def validate_site_checkin_radius(doc):
    """Mark approval required when Site employee checkin is outside ESS Location radius."""
    if doc.employee_location == "Site" or doc.staff_type == "Driver":
        return

    if not doc.location:
        return

    ess_location = frappe.db.get_value(
        "ESS Location",
        {"location": doc.employee_location},
        ["latitude", "longitude", "radius"],
        as_dict=True,
    )

    if not ess_location:
        return

    try:
        checkin_lat, checkin_lon = map(float, doc.location.split(","))
        ess_lat = float(ess_location.latitude)
        ess_lon = float(ess_location.longitude)
        ess_radius = float(ess_location.radius)
    except (TypeError, ValueError, AttributeError):
        return

    if ess_radius <= 0:
        return

    distance_in_meters = calculate_distance_km(
        checkin_lat, checkin_lon, ess_lat, ess_lon
    ) * 1000
    frappe.log_error(title="Check-in Distance Validation", message="Employee: {0}, Distance from ESS Location: {1:.2f} meters".format(doc.employee, distance_in_meters))
    if distance_in_meters > ess_radius:
        doc.approval_required = 1
        if doc.reports_to:
            doc.manager = frappe.db.get_value("Employee", doc.reports_to, "user_id")
       
def sync_leader_location_to_remote(checkin_doc):
    """
    Sync Employee Checkin to remote ERPs as Leader Location if employee is team leader
    """
    try:
        # Check if employee is team leader
        employee = checkin_doc.employee
        if not employee:
            return

        is_team_leader = frappe.get_cached_value("Employee", employee, "is_team_leader")
        staff_type = frappe.get_cached_value("Employee", employee, "staff_type")
        if not is_team_leader and staff_type != "Manager":
            return

        # Get employee company
        company = frappe.get_cached_value("Employee", employee, "company")

        # Prepare leader location data - send employee ID, not Employee Pull
        leader_location_data = {
            "employee": employee,  # Send actual Employee ID
            "company": company,
            "datetime": checkin_doc.time,
            "location": checkin_doc.get("location") or "Unknown",
            "team_leader": checkin_doc.team_leader,

        }

        # Get all enabled ERP Sync Settings
        sync_settings = frappe.get_all(
            "ERP Sync Settings",
            filters={"enabled": 1, "sync_leader_location": 1},
            fields=["name"],
        )

        if not sync_settings:
            return

        # Queue sync for each remote ERP
        for settings in sync_settings:
            # Create queue entry
            queue_doc = frappe.get_doc(
                {
                    "doctype": "ERP Sync Queue",
                    "erp_sync_settings": settings.name,
                    "doctype_name": "Leader Location",
                    "document_name": checkin_doc.name,
                    "sync_action": "Create/Update",
                    "status": "Pending",
                    "retry_count": 0,
                    "sync_data": json.dumps(leader_location_data, default=str),
                }
            )
            queue_doc.insert(ignore_permissions=True)
            frappe.db.commit()

            # Enqueue the sync job - immediate execution
            frappe.enqueue(
                "employee_self_service.employee_self_service.utils.erp_sync.process_sync_queue_item",
                queue="default",
                timeout=300,
                queue_name=queue_doc.name,
                is_async=True,
                now=True,  # Execute immediately
            )

    except Exception as e:
        frappe.log_error(
            message=frappe.get_traceback(),
            title="Error syncing Leader Location for checkin {0}".format(
                checkin_doc.name
            ),
        )

def distance_validation(doc):
    if not doc.employee or not doc.location or doc.auto_created_entry == 1:
        return

    last_checkin = frappe.db.get_all(
        "Employee Checkin",
        filters={
            "employee": doc.employee,
            "log_type":"IN",
            "name": ["!=", doc.name],
            "location": ["!=", ""]
        },
        fields=["location"],
        order_by="creation desc",
        limit=1
    )

    try:
        current_lat, current_lon = map(float, doc.location.split(","))
        last_lat, last_lon = map(float, last_checkin[0].location.split(","))
    except Exception:
        return
    address = get_address_from_lat_long(current_lat, current_lon)
    if address:
        doc.address = address

    if not last_checkin:
        return



    employee = frappe.db.get_value(
        "Employee",
        doc.employee,
        ["staff_type", "location","is_team_leader"],
        as_dict=True
    )

    if not employee:
        return

    staff_type = employee.get("staff_type")
    employee_location_type = employee.get("location")
    is_team_leader = employee.get("is_team_leader")

    if not (
        (is_team_leader == 1) or
        (staff_type == "Worker" and employee_location_type == "Site") or
        (staff_type == "Field")
    ):
        return

    distance = calculate_distance_km(
        current_lat, current_lon,
        last_lat, last_lon
    )
    allow_distance = frappe.db.get_single_value("Employee Self Service Settings","distance")
    if distance > allow_distance:
        doc.team_leader_location_changed = 1
        doc.distance_different = distance

def calculate_distance_km(lat1, lon1, lat2, lon2):
    R = 6371  # Earth radius in KM

    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])

    dlat = lat2 - lat1
    dlon = lon2 - lon1

    a = math.sin(dlat/2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon/2)**2
    c = 2 * math.asin(math.sqrt(a))


    return R * c


@frappe.whitelist()
def get_location_history(employee):
    """Get location history for the last 5 days with log_type IN"""
    from frappe.utils import add_days, nowdate, getdate

    start_date = add_days(getdate(nowdate()), -5)

    checkins = frappe.db.get_all(
        "Employee Checkin",
        filters={
            "employee": employee,
            "log_type": "IN",
            "location": ["!=", ""],
            "time": [">=", start_date],
        },
        fields=["name", "time", "location", "address", "team_leader_location_changed", "distance_different"],
        order_by="time desc",
    )

    return checkins


@frappe.whitelist()
def approve_checkin(checkin_name, log_time=None, ignore_permission=False):
    """Approve an employee checkin.

    ``ignore_permission`` skips the manager/Administrator check — used when the
    approval is driven by an already-authorised action (e.g. a Travelling CL being
    approved cascades approval to its linked out-of-location check-ins)."""
    doc = frappe.get_doc("Employee Checkin", checkin_name)

    # Check if user has permission to approve
    if not ignore_permission and not (
        frappe.session.user == "Administrator" or frappe.session.user == doc.manager
    ):
        frappe.throw("You don't have permission to approve this check-in")

    # Update log time if provided
    if log_time:
        doc.time = log_time

    # Set approved field
    doc.approved = 1
    doc.save(ignore_permissions=True)

    # Process attendance for the employee on that day
    from employee_self_service.employee_self_service.utils.daily_attendance import (
        process_employee_attendance,
    )
    from frappe.utils import getdate, today

    attendance_date = getdate(doc.time)
    employee = doc.employee
    employee_location = frappe.db.get_value("Employee", employee, "location")

    # Only a PAST day is settled enough to mark attendance from. The employee is
    # still working today, so the check-out — and with it the working hours, the
    # early-exit mark and any Half Day — has not happened yet; processing now
    # would freeze the day on the check-in alone. Today's approval is left for
    # the midnight cron (process_daily_attendance), which runs the day once it is
    # complete. Same rule as the mobile approval path (otpl_approval.approve_checkin).
    if attendance_date >= getdate(today()):
        return {
            "status": "success",
            "message": (
                "Check-in approved successfully. Attendance for today will be "
                "processed after the day ends."
            ),
        }

    try:
        # Check if attendance already exists
        existing_attendance = frappe.db.get_value(
            "Attendance",
            {"employee": employee, "attendance_date": attendance_date, "docstatus": 1},
            ["name", "leave_application"],
            as_dict=True,
        )

        if existing_attendance:
            if existing_attendance.leave_application:
                # Leave-based attendance exists, don't process
                return {
                    "status": "success",
                    "message": "Check-in approved successfully. Attendance not processed due to existing leave application.",
                }
            else:
                # Cancel existing attendance to reprocess
                att_doc = frappe.get_doc("Attendance", existing_attendance.name)
                att_doc.cancel()
                frappe.db.commit()

        # Process attendance for the day
        result = process_employee_attendance(
            employee, employee_location, attendance_date
        )

        return {
            "status": "success",
            "message": "Check-in approved and attendance processed successfully",
            "attendance_result": result,
        }
    except Exception as e:
        frappe.log_error(
            title="Approve Checkin - Attendance Processing Error: {0}".format(employee),
            message=frappe.get_traceback(),
        )
        return {
            "status": "success",
            "message": "Check-in approved successfully but attendance processing failed. Please check error logs.",
        }

    return {"status": "success", "message": "Check-in approved successfully"}

def fetch_employee_details(doc):
    employee_details = frappe.db.get_value(
        "Employee",
        doc.employee,
        ["name","business_vertical","sales_order","external_sales_order",
        "external_order","external_so","external_business_vertical","staff_type","location","external_reporting_manager","external_report_to","reports_to","status","is_team_leader","travelling","temp_tl"],as_dict=True)

    if employee_details.status != "Active":
        frappe.throw("Employee is not active")
    # field mapping
    if employee_details.external_sales_order:
        doc.sales_order = employee_details.external_order
    else:
        doc.sales_order = employee_details.sales_order

    if employee_details.external_business_vertical:
        doc.business_vertical = employee_details.external_business_vertical
    else:
        doc.business_vertical = employee_details.business_vertical

    if employee_details.external_reporting_manager:
        doc.reports_to = employee_details.external_report_to
        doc.reports_to_name = frappe.db.get_value("Employee Pull", employee_details.external_report_to, "employee_name")
    else:
        doc.reports_to = employee_details.reports_to
        doc.reports_to_name = frappe.db.get_value("Employee", employee_details.reports_to, "employee_name")
    doc.team_leader = employee_details.is_team_leader

    doc.employee_location = employee_details.location
    doc.staff_type = employee_details.staff_type
    if employee_details.get("temp_tl") == 1:
        doc.team_leader = 1
    if doc.staff_type == "Worker" and doc.employee_location == "Site" and doc.log_type == "IN":
        if employee_details.get("travelling") == 1:
            doc.checkin_type = "Travelling"
            # doc.approval_required = 1
            # doc.manager = frappe.db.get_value("Employee",doc.reports_to,"user_id")
        elif frappe.db.exists("ESS Location",{"reporting_manager": doc.reports_to}):
            doc.checkin_type = "ESS Location"
        else:
            doc.checkin_type = "Near By Team Leader"



def get_address_from_lat_long(lat, lon):
    try:
        url = "https://nominatim.openstreetmap.org/reverse"

        params = {
            "format": "json",
            "lat": lat,
            "lon": lon,
            "zoom": 18,
            "addressdetails": 1
        }

        headers = {
            "User-Agent": "Frappe-HRMS-Checkin/1.0"
        }

        response = requests.get(
            url,
            params=params,
            headers=headers,
            timeout=10
        )

        if response.status_code != 200:
            return None

        data = response.json()

        if data.get("display_name"):
            return data["display_name"]

        address = data.get("address", {})
        parts = [
            address.get("road"),
            address.get("city"),
            address.get("state"),
            address.get("postcode"),
            address.get("country"),
        ]

        return ", ".join([p for p in parts if p])

    except Exception:
        frappe.log_error(
            title="Reverse Geocoding Failed",
            message=frappe.get_traceback()
        )

    return None

def validate(doc,method):
    emp = frappe.db.get_value(
        "Employee",
        doc.employee,
        ["location","staff_type","is_team_leader","employee_availability"],as_dict=True
    )
    if emp.employee_availability == "On Leave":
        on_leave_message = frappe.db.get_value("Employee Self Service Settings","Employee Self Service Settings","on_leave_message")
        frappe.throw(on_leave_message or "You are currently on leave. Please contact your administrator for more details.")
    enable_device_restrictions = frappe.db.get_value("Employee Self Service Settings", "Employee Self Service Settings", "enable_device_restrictions")
    if enable_device_restrictions == 1:
        if not frappe.db.exists("Employee Device Registration",{"employee":doc.employee}):
            frappe.throw(_("Your device is not registered. Please log out of the app and log in again."))

    # Validate: each employee cannot have more than one IN or OUT log on the same date
    if doc.time and doc.log_type in ("IN", "OUT"):
        from frappe.utils import getdate, add_days, get_datetime_str
        checkin_date = getdate(doc.time)
        day_start = get_datetime_str(checkin_date)
        day_end = get_datetime_str(add_days(checkin_date, 1))

        conditions = """employee = %(employee)s AND log_type = %(log_type)s
            AND time >= %(day_start)s AND time < %(day_end)s"""
        query_params = {
            "employee": doc.employee,
            "log_type": doc.log_type,
            "day_start": day_start,
            "day_end": day_end,
            "rejected": 0
        }
        if not doc.is_new():
            conditions += " AND name != %(name)s"
            query_params["name"] = doc.name

        existing = frappe.db.sql(
            "SELECT COUNT(*) FROM `tabEmployee Checkin` WHERE " + conditions,
            query_params
        )[0][0]

        if existing:
            frappe.throw(
                _("Employee {0} already has a {1} record for {2}. Only one {1} entry is allowed per day.").format(
                    doc.employee, doc.log_type, checkin_date
                )
            )
    fetch_employee_details(doc)
    validate_site_checkin_has_order(doc)


def validate_site_checkin_has_order(doc):
    """Refuse a Site employee's check-in when no sales order is allocated.

    Client rule (2026-11-16): without an order the day's salary cannot be
    costed to a job and falls to the dummy order, so the app must stop the
    check-in and say an order has to be allocated. Only Site staff, only a new
    IN punch (check-out is never blocked). An order is either the Tranz Rail
    sales order or the external (Oberoi Thermit) order that
    fetch_employee_details has just put on the punch. Travelling employees
    and auto-created entries are left alone - travelling staff may report to a
    manager with no order on purpose.
    """
    if not doc.is_new() or doc.log_type != "IN" or doc.get("auto_created_entry"):
        return
    if doc.get("employee_location") != "Site":
        return
    if doc.get("order") or doc.get("sales_order"):
        return
    if doc.flags.get("nearby_team_leader_order"):
        return
    if doc.get("checkin_type") == "Travelling":
        return
    from employee_self_service.employee_self_service.doctype.travel_request.travel_request import (
        is_employee_travelling,
    )
    if is_employee_travelling(doc.employee):
        return
    frappe.throw(_("Order no. has not been allocated to you. An order no. has to be allocated "
                   "before you can check in. Please contact your team leader or administrator."),
                 title=_("Order Not Allocated"))
