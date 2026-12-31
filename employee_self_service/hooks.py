from . import __version__ as app_version

app_name = "employee_self_service"
app_title = "Employee Self Service"
app_publisher = "Nesscale Solutions Private Limited"
app_description = "Employee Self Service"
app_email = "info@nesscale.com"
app_license = "MIT"

# Includes in <head>
# ------------------

after_install = "employee_self_service.setup.after_install"
after_migrate = "employee_self_service.setup.after_install"


# include js, css files in header of desk.html
# app_include_css = "/assets/employee_self_service/css/employee_self_service.css"

# Restricts every Employee link picker (in this app and OTPL Accounting) to
# Active employees. Declared in one place because Frappe v12 has no link_filters
# DocField property — see the file for the map and the deliberate exclusions.
app_include_js = "/assets/employee_self_service/js/employee_active_filter.js"

# include js, css files in header of web template
# web_include_css = "/assets/employee_self_service/css/employee_self_service.css"
# web_include_js = "/assets/employee_self_service/js/employee_self_service.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "employee_self_service/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {"Employee Checkin": "public/js/employee_checkin.js","Employee": "public/js/employee.js"}
doctype_list_js = {"Employee Group" : "public/js/employee_group.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "employee_self_service.utils.jinja_methods",
# 	"filters": "employee_self_service.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "employee_self_service.install.before_install"
# after_install = "employee_self_service.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "employee_self_service.uninstall.before_uninstall"
# after_uninstall = "employee_self_service.uninstall.after_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "employee_self_service.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }
doc_events = {
    "ToDo": {
        "after_insert": "employee_self_service.mobile.v1.ess.send_notification_for_task_assign"
    },
    "Employee Checkin": {
        "after_insert": "employee_self_service.employee_self_service.utils.otpl_attendance.after_employee_checkin_insert",
        "validate": [
            "employee_self_service.employee_self_service.utils.otpl_attendance.validate",
            "employee_self_service.employee_self_service.utils.forced_leave.validate_checkin"
        ]
    },
    "Attendance": {
        "on_submit": "employee_self_service.employee_self_service.utils.travelling_cl_credit.on_attendance_change",
        "on_cancel": "employee_self_service.employee_self_service.utils.travelling_cl_credit.on_attendance_change"
    },
    "Employee": {
        "on_update": [
            "employee_self_service.employee_self_service.utils.employee.assign_team_leader_role_on_temp_tl",
            "employee_self_service.employee_self_service.utils.employee_worker_sync.update_worker_fields_from_manager",
            "employee_self_service.employee_self_service.utils.erp_sync.sync_employee_to_remote",
            "employee_self_service.employee_self_service.doctype.employee_device_registration.employee_device_registration.update_device_registration_status"
        ],
        "validate": [
            "employee_self_service.employee_self_service.utils.employee_worker_sync.sync_worker_fields_before_save",
            "employee_self_service.employee_self_service.utils.forced_leave.validate_employee"
        ],
        "before_validate": "employee_self_service.employee_self_service.utils.employee.validate_employee"
    },
    "Employee Pull": {
        "on_update": "employee_self_service.employee_self_service.utils.employee_worker_sync.update_workers_from_employee_pull"
    },
    "Sales Order": {
        "on_update": "employee_self_service.employee_self_service.utils.erp_sync.sync_sales_order_to_remote",
    },
    "Purchase Order": {
        "on_submit": "employee_self_service.employee_self_service.doctype.otpl_expense.otpl_expense.on_purchase_order_submit",
    },
    "User": {
        "on_update": "employee_self_service.employee_self_service.utils.user_role_sync.sync_employee_fields_from_user_roles"
    },
    "Leave Application": {
        "before_insert": "employee_self_service.employee_self_service.utils.leave_application_guard.block_direct_creation",
        "before_submit": "employee_self_service.employee_self_service.utils.leave_application_guard.block_direct_creation",
        "before_cancel":"employee_self_service.employee_self_service.doctype.otpl_leave.otpl_leave.validate_leave_application_cancel",
        "on_submit": [
            "employee_self_service.employee_self_service.utils.travelling_cl_credit.on_leave_application_change",
            "employee_self_service.employee_self_service.utils.attendance_reminder.on_leave_application_change"
        ],
        "on_cancel": [
            "employee_self_service.employee_self_service.utils.travelling_cl_credit.on_leave_application_change",
            "employee_self_service.employee_self_service.utils.attendance_reminder.on_leave_application_change"
        ]
    },
    "OTPL Leave": {
        "on_update": "employee_self_service.employee_self_service.utils.attendance_reminder.on_otpl_leave_update"
    },
    "Leave Allocation": {
        "before_validate": "employee_self_service.employee_self_service.utils.leave_allocation.allow_overlapping_casual_leave"
    },
    "Team Leader Location Log": {
        "after_insert": "employee_self_service.employee_self_service.utils.team_leader_location.after_team_leader_location_update_insert"
    },
    "*": {
        "after_insert": "employee_self_service.send_notification.notification",
        "on_update": "employee_self_service.send_notification.notification",
        "on_change": "employee_self_service.send_notification.notification",
        "on_submit": "employee_self_service.send_notification.notification",
        "before_cancel": "employee_self_service.send_notification.notification",
        "after_cancel": "employee_self_service.send_notification.notification"
    }
    # "Comment": {
    #     "after_insert": "employee_self_service.mobile.ess.send_notification_on_task_comment"
    # },
}

# Scheduled Tasks
# ---------------

scheduler_events = {
    "daily": [
        "employee_self_service.mobile.v1.ess.daily_notice_board_event",
        "employee_self_service.employee_self_service.utils.erp_sync.sync_employee_leave_status_to_remote"
    ],
    "cron": {
        "0 9 * * *": [
            "employee_self_service.mobile.v1.ess.send_notification_on_event",
            "employee_self_service.mobile.v1.ess.on_holiday_event"
        ],
        "0 0 * * *": [
            "employee_self_service.employee_self_service.utils.auto_checkout.auto_checkout_driver",
            "employee_self_service.employee_self_service.utils.daily_attendance.process_daily_attendance",
            "employee_self_service.employee_self_service.doctype.travel_request.travel_request.process_travel_requests",
            "employee_self_service.employee_self_service.utils.travelling_cl_credit.credit_travelling_cl_holidays"
        ],
        "45 0 * * *": [
            "employee_self_service.employee_self_service.utils.attendance_discrepancy_email.send_attendance_discrepancy_email"
        ],
        "*/5 * * * *": [
            "employee_self_service.employee_self_service.utils.erp_sync.process_pending_sync_queue"
        ]
    },
}

# Testing
# -------

# before_tests = "employee_self_service.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "employee_self_service.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "employee_self_service.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]


# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"employee_self_service.auth.validate"
# ]

fixtures = [
    {
        "dt": "Custom Field",
        "filters": [["dt", "in", [
            "Employee Checkin",
            "Branch",
            "Attendance"
        ]]],
    },
    {
        "dt": "Custom Field",
        "filters": [["name", "in", [
            "Employee-no_validation",
            "Employee-no_validation_base_salary",
            "Employee-forced_leave",
            "Employee-forced_leave_from_date",
            "Employee-forced_leave_to_date",
            "Sales Order-external_sales_order"
        ]]],
    }
]
