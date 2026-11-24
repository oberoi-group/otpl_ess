# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt

"""Forced Leave for a date range, past dates included.

The daily attendance job only marks Forced Leave going forward, for employees
flagged on the Employee master. This form does the same for a chosen range:
each working day becomes Present with Attendance.forced_leave set (salary
paid, no TA/DA in OTPL Payroll), exactly as the daily job would have made it.

Per day:
  * before joining date          -> skipped
  * holiday                      -> skipped (the daily job skips them too)
  * Absent attendance            -> cancelled and replaced by Forced Leave
  * Present / Half Day / On Leave-> skipped (worked, or already on leave)
  * no attendance, Leave App.    -> skipped (on leave)
  * no attendance                -> Forced Leave created

Cancelling the form reverses it: the Forced Leave attendance is cancelled and
each replaced Absent is restored as an amendment of the original.
"""

from __future__ import unicode_literals
import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate, add_days, today, date_diff

from employee_self_service.employee_self_service.utils.daily_attendance import (
	create_attendance_record, is_holiday_for_employee,
)


class OTPLForcedLeave(Document):
	def validate(self):
		if getdate(self.from_date) > getdate(self.to_date):
			frappe.throw(_("From Date cannot be after To Date"))
		if getdate(self.to_date) > getdate(today()):
			frappe.throw(_("To Date cannot be in the future: attendance cannot be marked ahead."))
		self.validate_no_submitted_payroll()

	def before_submit(self):
		# Done here rather than on_submit so the per-day rows are saved with the doc.
		self.set("days", [])
		for i in range(date_diff(self.to_date, self.from_date) + 1):
			self.append("days", self.mark_day(add_days(self.from_date, i)))

		if not any(d.attendance for d in self.days):
			frappe.throw(
				_("No day in this range could be marked as Forced Leave:") + "<br><br>"
				+ "<br>".join("{0}: {1}".format(d.date, d.result) for d in self.days),
				title=_("Nothing To Mark"),
			)

	def before_cancel(self):
		self.validate_no_submitted_payroll()

	def on_cancel(self):
		for d in self.days:
			# Forced Leave first: the restored Absent would otherwise clash with it.
			if d.attendance and frappe.db.get_value("Attendance", d.attendance, "docstatus") == 1:
				_cancel_attendance(d.attendance)
			if d.replaced_attendance:
				_restore_attendance(d.replaced_attendance)

	def mark_day(self, date):
		row = {"date": date}
		joined = frappe.db.get_value("Employee", self.employee, "date_of_joining")
		if joined and getdate(date) < getdate(joined):
			row["result"] = "Skipped: before joining"
			return row
		if is_holiday_for_employee(self.employee, date):
			row["result"] = "Skipped: holiday"
			return row

		att = frappe.db.get_value(
			"Attendance",
			{"employee": self.employee, "attendance_date": date, "docstatus": 1},
			["name", "status"], as_dict=True,
		)
		if att and att.status != "Absent":
			row["result"] = "Skipped: already {0}".format(att.status)
			return row
		if not att and frappe.db.exists("Leave Application", {
				"employee": self.employee, "docstatus": 1,
				"from_date": ["<=", date], "to_date": [">=", date]}):
			row["result"] = "Skipped: Leave Application"
			return row

		if att:
			_cancel_attendance(att.name)
			row["replaced_attendance"] = att.name

		row["attendance"] = create_attendance_record(
			employee=self.employee,
			date=date,
			status="Present",
			late_entry=False,
			early_exit=False,
			working_hours=0,
			remarks="Forced Leave ({0}): salary paid, no TA/DA".format(self.name),
			extra={"forced_leave": 1},
		)
		row["result"] = "Replaced Absent" if att else "Created"
		return row

	def validate_no_submitted_payroll(self):
		"""Salary for a period already on a submitted OTPL Payroll is booked;
		changing its attendance now would not reach the ledger."""
		payrolls = frappe.db.sql_list(
			"""SELECT DISTINCT p.name
			   FROM `tabOTPL Payroll Detail` d
			   INNER JOIN `tabOTPL Payroll` p ON p.name = d.parent
			   WHERE p.docstatus = 1 AND d.employee = %(employee)s
			     AND p.from_date <= %(to_date)s AND p.to_date >= %(from_date)s""",
			{"employee": self.employee, "from_date": self.from_date, "to_date": self.to_date},
		)
		if payrolls:
			frappe.throw(
				_("{0} is on submitted OTPL Payroll {1} for these dates. Cancel the payroll "
				  "first, then recalculate it after this Forced Leave.")
				.format(self.employee, ", ".join(payrolls)),
				title=_("Payroll Already Submitted"),
			)


def _cancel_attendance(name):
	att = frappe.get_doc("Attendance", name)
	att.flags.ignore_permissions = True
	att.flags.ignore_links = True
	att.cancel()


def _restore_attendance(name):
	"""Bring back a replaced Absent as an amendment of the cancelled original."""
	old = frappe.get_doc("Attendance", name)
	new = frappe.copy_doc(old)
	new.amended_from = old.name
	new.flags.ignore_permissions = True
	new.insert()
	new.submit()
