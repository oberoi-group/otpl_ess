# -*- coding: utf-8 -*-
# Copyright (c) 2025, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt

from __future__ import unicode_literals
import frappe
from frappe.model.document import Document
from frappe.utils import date_diff, add_days, getdate, get_first_day, get_last_day, nowdate, flt, formatdate
from employee_self_service.employee_self_service.utils.erp_sync import push_leave_to_remote_erp
from employee_self_service.employee_self_service.utils.travelling_cl_credit import (
	CL_ENCASHMENT_ONLY_STAFF_TYPES,
)
from employee_self_service.employee_self_service.utils.leave_escalation import (
	resolve_external_manager_pull,
	resolve_approver_chain,
	get_employee_contact,
	get_employee_pull_contact,
)
from employee_self_service.employee_self_service.utils.system_user import as_system_user
from erpnext.hr.doctype.leave_application.leave_application import get_leave_balance_on

class OTPLLeave(Document):
	def validate(self):
		"""
		Validate OTPL Leave before saving
		"""
		# "From Date must be today or later" — enforced only on first save
		# (creation), so editing/approving an existing leave whose from_date has
		# since passed is not blocked.
		if self.is_new() and self.from_date:
			if getdate(self.from_date) < getdate(nowdate()):
				frappe.throw("Leave From Date cannot be in the past. Please select today or a later date.")

		# Short leave must be single day, no half day
		if self.short_leave:
			self.half_day = 0
			self.to_date = self.from_date
			self.total_no_of_days = 1
			if self.approved_from_date:
				self.approved_to_date = self.approved_from_date
				self.total_no_of_approved_days = 1
			self.validate_short_leave_limit()
			self.validate_no_half_day_conflict()
		else:
			if self.half_day:
				self.validate_half_day()

			# Calculate total number of days. Sundays / holidays are not leave days
			# once the holiday rule is on (utils/holiday_rule.py), except for
			# people with AL, whose leave still counts them.
			if self.from_date and self.to_date:
				self.total_no_of_days = self._leave_day_count(self.from_date, self.to_date)
				if self.half_day:
					self.total_no_of_days -= 0.5
			if self.approved_from_date and self.approved_to_date:
				self.total_no_of_approved_days = self._leave_day_count(
					self.approved_from_date, self.approved_to_date)
				if self.half_day:
					self.total_no_of_approved_days -= 0.5

		# A half day that was merged into a full-day leave is final. Re-opening it
		# would leave the date with BOTH a full-day Leave Application and a live
		# half day — a double-counted day. The whole day's leave is withdrawn by
		# cancelling the full-day leave it was merged into, not this record.
		if self.merged_into and self.status != "Cancelled":
			frappe.throw(
				"This half day was combined with the other half day on the same date "
				"into a single full-day leave ({0}), so it cannot be re-opened. "
				"To withdraw the day's leave, cancel {0} instead.".format(self.merged_into),
				title="Merged Half Day"
			)

		self.validate_no_overlapping_leave()

		# Validate status change to Cancelled
		if not self.get("__islocal"):
			doc_before_save = self.get_doc_before_save()
			if doc_before_save and doc_before_save.status != "Cancelled" and self.status == "Cancelled":
				# Only allow Cancelled status if previously Approved
				if doc_before_save.status != "Approved":
					frappe.throw("OTPL Leave can only be cancelled if it is Approved", title="Invalid Status Change")

		# Add any necessary validation logic here
		employee_doc = frappe.get_doc("Employee", self.employee)

		# Track approver contact details (name + mobile) as we determine the approver.
		# Cannot use fetch_from since approver may be either an internal User
		# or an external Employee Pull record.
		approver_name = None
		approver_mobile = None

		if (
			employee_doc.staff_type == "Worker"
			and employee_doc.location == "Site"
			and not employee_doc.is_team_leader
		):
			# Worker on site (not a team leader): approval goes to the
			# Business Line Manager defined on the Business Line, same as Travel Request.
			business_vertical = employee_doc.business_vertical or employee_doc.external_business_vertical
			if not business_vertical:
				frappe.throw("Employee does not have a Business Vertical assigned. Please contact HR.")
			business_line_doc = frappe.get_doc("Business Line", business_vertical)
			if not business_line_doc.reporting_manager and not business_line_doc.external_reporting_manager:
				frappe.throw("Business Line does not have a Reporting Manager assigned. Please contact HR.")

			# Reset before resolving — chain may transition between internal/external.
			self.approver = ""
			self.is_external_manager = 0
			self.external_manager = ""

			if business_line_doc.reporting_manager:
				resolved = resolve_approver_chain(
					{"type": "internal", "employee": business_line_doc.reporting_manager},
					on_date=self.from_date,
					strict=True,
				)
				if resolved:
					if resolved.get("type") == "internal":
						report_to = resolved.get("employee")
						user = frappe.db.get_value("Employee", report_to, "user_id")
						if user:
							self.approver = user
							approver_name, approver_mobile = get_employee_contact(report_to)
					else:
						pull = resolved.get("pull") or {}
						self.is_external_manager = 1
						self.external_manager = pull.get("employee")
						approver_name = pull.get("employee_name")
						approver_mobile = pull.get("mobile_no")

			if business_line_doc.external_reporting_manager and not self.is_external_manager and not self.approver:
				resolved = resolve_approver_chain(
					{"type": "external", "pull_name": business_line_doc.external_reporting_manager},
					on_date=self.from_date,
					strict=True,
				)
				if resolved:
					if resolved.get("type") == "external":
						pull = resolved.get("pull") or {}
						self.is_external_manager = 1
						self.external_manager = pull.get("employee")
						approver_name = pull.get("employee_name")
						approver_mobile = pull.get("mobile_no")
					else:
						report_to = resolved.get("employee")
						user = frappe.db.get_value("Employee", report_to, "user_id")
						if user:
							self.approver = user
							approver_name, approver_mobile = get_employee_contact(report_to)
		elif employee_doc.external_reporting_manager == 1:
			resolved = resolve_approver_chain(
				{"type": "external", "pull_name": employee_doc.external_report_to},
				on_date=self.from_date,
				strict=True,
			)
			if resolved and resolved.get("type") == "external":
				pull = resolved.get("pull") or {}
				self.is_external_manager = 1
				self.external_manager = pull.get("employee")
				self.approver = ""
				approver_name = pull.get("employee_name")
				approver_mobile = pull.get("mobile_no")
			elif resolved and resolved.get("type") == "internal":
				report_to = resolved.get("employee")
				user = frappe.db.get_value("Employee", report_to, "user_id")
				if user:
					self.approver = user
					self.is_external_manager = 0
					self.external_manager = ""
					approver_name, approver_mobile = get_employee_contact(report_to)
		else:
			if employee_doc.reports_to:
				resolved = resolve_approver_chain(
					{"type": "internal", "employee": employee_doc.reports_to},
					on_date=self.from_date,
					strict=True,
				)
				if resolved and resolved.get("type") == "internal":
					report_to = resolved.get("employee")
					user = frappe.db.get_value("Employee", report_to, "user_id")
					if user:
						self.approver = user
						self.is_external_manager = 0
						self.external_manager = ""
						approver_name, approver_mobile = get_employee_contact(report_to)
				elif resolved and resolved.get("type") == "external":
					pull = resolved.get("pull") or {}
					self.is_external_manager = 1
					self.external_manager = pull.get("employee")
					self.approver = ""
					approver_name = pull.get("employee_name")
					approver_mobile = pull.get("mobile_no")

		# All branches must produce an approver. If the escalation chain found
		# no available manager (everyone on leave), block the save with a
		# clear error so HR can fix the chain.
		if not self.approver and not self.is_external_manager:
			frappe.throw(
				"No available approver found — all managers in the escalation chain are on leave. Please contact HR.",
				title="No Approver Available",
			)

		# Applicant contact + Approver contact
		applicant_name, applicant_mobile = get_employee_contact(self.employee)
		if applicant_name and not self.employee_name:
			self.employee_name = applicant_name
		self.applicant_mobile_no = applicant_mobile or ""
		self.approver_name = approver_name or ""
		self.approver_mobile_no = approver_mobile or ""

		if employee_doc.location == "Site" and employee_doc.staff_type == "Worker":
			if self.short_leave == 1 or self.half_day == 1:
				frappe.throw("Short Leave or Half Day not allowed")

	def _holidays_not_booked(self, from_date, to_date):
		"""Holidays between the dates that this leave does not book (rule 3 of
		utils/holiday_rule.py). Empty when the rule is off or the employee has AL."""
		from employee_self_service.employee_self_service.utils.holiday_rule import (
			leave_holidays_to_skip,
		)
		if not (self.employee and from_date and to_date):
			return set()
		return leave_holidays_to_skip(self.employee, from_date, to_date)

	def _leave_day_count(self, from_date, to_date):
		"""Calendar days between the dates, without the holidays not booked as leave."""
		days = date_diff(to_date, from_date) + 1
		return days - len(self._holidays_not_booked(from_date, to_date))

	def validate_half_day(self):
		"""Validate a Half Day leave.

		A Half Day leave no longer creates a Leave Application for the half day
		itself — daily attendance processes that day for real (Half Day status,
		plus late / early marks against leave-shifted thresholds). For that to
		work two things must hold:

		1. half_day_period must be known, so attendance can tell which side of
		   the shift the leave falls on. The mobile app has sent this reliably
		   since Mar-2026; older records may have it blank, so it is only
		   enforced on new records and at approval time (a blank one can still
		   be cancelled).
		2. The half day must sit at the FIRST or LAST day of the leave. The rest
		   of the range still becomes a Leave Application, and carving the half
		   day out of an edge always leaves one contiguous block — a half day in
		   the middle would split the range in two.

		The date range is never rewritten here: a Half Day may legitimately be
		one end of a multi-day leave (e.g. half day Fri + full day Sat).
		"""
		if self.status == "Cancelled":
			return

		if not self.half_day_date:
			self.half_day_date = self.from_date

		if self.from_date and self.to_date:
			half_day_date = getdate(self.half_day_date)
			if half_day_date not in (getdate(self.from_date), getdate(self.to_date)):
				frappe.throw(
					"The Half Day must be the first or the last day of the leave "
					"({0} to {1}), but it is set to {2}.".format(
						self.from_date, self.to_date, self.half_day_date
					),
					title="Invalid Half Day Date"
				)

		if not self.half_day_period and (self.is_new() or self.status == "Approved"):
			frappe.throw(
				"Please select the Half Day Period (First Half or Second Half). "
				"Attendance needs it to know when the employee is due in or out.",
				title="Half Day Period Required"
			)

		# A given half of a day can only be taken once. If another live Half Day
		# already claims the same date + same period, this one is a duplicate of
		# that half — reject it. (First Half + Second Half is fine and instead
		# merges into a full-day leave; that is the OPPOSITE period, not this.)
		duplicate = self._same_period_conflict(self.half_day_date, want_short_leave=False)
		if duplicate:
			frappe.throw(
				"A Half Day leave ({0}) is already applied for {1} ({2}). The same half "
				"of the day cannot be applied twice.".format(
					duplicate, getdate(self.half_day_date), self.half_day_period
				),
				title="Half Day Already Applied"
			)

	def validate_short_leave_limit(self):
		"""Validate that employee has not exceeded 2 short leaves in the month"""
		if self.status == "Cancelled":
			return

		leave_date = getdate(self.from_date)
		month_start = str(get_first_day(leave_date))
		month_end = str(get_last_day(leave_date))

		query = """
			SELECT COUNT(*) FROM `tabOTPL Leave`
			WHERE employee = %s
			AND short_leave = 1
			AND from_date BETWEEN %s AND %s
			AND status IN ('Pending', 'Approved')
		"""
		params = [self.employee, month_start, month_end]

		if not self.get("__islocal") and self.name:
			query += " AND name != %s"
			params.append(self.name)

		existing_count = frappe.db.sql(query, params)[0][0] or 0
		if existing_count >= 2:
			frappe.throw(
				f"Maximum 2 Short Leaves are allowed per month. "
				f"Employee already has {existing_count} Short Leave(s) in {leave_date.strftime('%B %Y')}.",
				title="Short Leave Limit Exceeded"
			)

	def _same_period_conflict(self, date, want_short_leave):
		"""The employee's other live OTPL Leave covering the SAME date and the SAME
		half-day period as this one.

		Short Leave and Half Day both store their side of the shift in
		`half_day_period`, so an overlap means the two claim the same half of the
		same day. Different halves (e.g. Half Day First Half + Short Leave Second
		Half) do not overlap and are left alone.

		``want_short_leave`` picks which kind to look for: a Short Leave (when the
		caller is a Half Day) or a Half Day (when the caller is a Short Leave).
		Periods are normalised before comparison because the mobile app stores the
		field already translated for some locales.
		"""
		from employee_self_service.employee_self_service.utils.daily_attendance import (
			normalize_half_day_period,
		)

		period = normalize_half_day_period(self.half_day_period)
		if not (period and date and self.employee):
			return None

		if want_short_leave:
			# Short Leave is single-day and keeps its date in from_date.
			filters = {"short_leave": 1, "from_date": getdate(date)}
		else:
			filters = {"half_day": 1, "half_day_date": getdate(date)}

		filters.update({
			"name": ["!=", self.name or ""],
			"employee": self.employee,
			"status": ["in", ["Pending", "Approved"]],
		})

		for row in frappe.get_all("OTPL Leave", filters=filters,
		                          fields=["name", "half_day_period"]):
			if normalize_half_day_period(row.half_day_period) == period:
				return row.name

		return None

	@staticmethod
	def _leave_days(from_date, to_date, half_day=0, half_day_date=None):
		"""(full days, half day date) of a leave range. Single-day Half Day → no full days."""
		if not (from_date and to_date):
			return set(), None
		start, end = getdate(from_date), getdate(to_date)
		full = {add_days(start, i) for i in range(date_diff(end, start) + 1)}
		half = None
		if half_day:
			half = getdate(half_day_date) if half_day_date else start
			full.discard(half)
		return full, half

	def _own_range(self):
		if self.status == "Approved" and self.approved_from_date and self.approved_to_date:
			return self.approved_from_date, self.approved_to_date
		return self.from_date, self.to_date

	def validate_no_overlapping_leave(self):
		"""Refuse a leave whose dates are already covered by another live leave.

		A second Pending / Approved leave for the same days could never be honoured
		— its Leave Application would collide with the first one — and only clutters
		the approver's list. Checked when a leave is applied, approved or its dates
		change. Half Day against Half Day on the same date stays with
		validate_half_day (opposite halves are allowed and merged); Short Leave
		has its own rules.
		"""
		if self.short_leave or self.status not in ("Pending", "Approved"):
			return
		# Applying or changing dates: any live leave blocks. Approving: only an
		# Approved one does, so one of an existing pair of Pending duplicates can
		# still be approved (the other is then refused when its turn comes).
		blocking = ["Pending", "Approved"]
		if not self.is_new():
			before = self.get_doc_before_save()
			if before and before.status == self.status and all(
				str(before.get(f) or "") == str(self.get(f) or "")
				for f in ("from_date", "to_date", "approved_from_date", "approved_to_date",
				          "half_day", "half_day_date")):
				return
			if before and before.status != "Approved" and self.status == "Approved":
				blocking = ["Approved"]

		own_from, own_to = self._own_range()
		own_full, own_half = self._leave_days(own_from, own_to, self.half_day, self.half_day_date)
		if not (own_full or own_half):
			return
		own_all = own_full | ({own_half} if own_half else set())

		lo, hi = min(own_all), max(own_all)
		others = frappe.db.sql("""
			select name, status, from_date, to_date, approved_from_date, approved_to_date,
				half_day, half_day_date
			from `tabOTPL Leave`
			where employee = %(employee)s and name != %(name)s and status in %(blocking)s
				and ifnull(short_leave, 0) = 0
				and ((from_date <= %(hi)s and to_date >= %(lo)s)
					or (approved_from_date <= %(hi)s and approved_to_date >= %(lo)s))
			order by from_date""", {"employee": self.employee, "name": self.name or "",
				"blocking": tuple(blocking), "lo": lo, "hi": hi}, as_dict=True)

		for o in others:
			if o.status == "Approved" and o.approved_from_date and o.approved_to_date:
				o_from, o_to = o.approved_from_date, o.approved_to_date
			else:
				o_from, o_to = o.from_date, o.to_date
			o_full, o_half = self._leave_days(o_from, o_to, o.half_day, o.half_day_date)
			clash = (own_full & o_full) | (own_full & ({o_half} if o_half else set()))
			if own_half and own_half in o_full:
				clash.add(own_half)
			if clash:
				days = sorted(clash)
				when = formatdate(days[0]) if len(days) == 1 else "{0} to {1}".format(
					formatdate(days[0]), formatdate(days[-1]))
				frappe.throw(
					"Leave {0} ({1}) from {2} to {3} already covers {4}. The same dates "
					"cannot be applied twice. Apply only for the other dates, or get {0} "
					"rejected or cancelled first.".format(
						o.name, o.status, formatdate(o_from), formatdate(o_to), when),
					title="Leave Already Applied"
				)

	def validate_no_half_day_conflict(self):
		"""A Short Leave cannot be taken for a half the employee is already off for.

		If a Half Day already claims the same period of the same date, the employee
		is away for that entire half — a Short Leave (a shorter absence inside the
		working half) is meaningless there, so it is rejected. The reverse order is
		allowed and handled by ``override_short_leave_with_half_day``: applying the
		Half Day supersedes the Short Leave.
		"""
		if self.status == "Cancelled":
			return

		other = self._same_period_conflict(self.from_date, want_short_leave=False)
		if other:
			frappe.throw(
				"A Half Day leave ({0}) is already applied for {1} ({2}), so the employee "
				"is already off for that half of the day. A Short Leave cannot be applied "
				"for the same period. Cancel {0} first if the Short Leave is what you want."
				.format(other, getdate(self.from_date), self.half_day_period),
				title="Half Day Already Applied"
			)

	def override_short_leave_with_half_day(self):
		"""A Half Day supersedes a Short Leave already applied for the same period.

		The Short Leave was a partial absence inside that half; the Half Day means
		the employee is away for all of it, so the Short Leave is redundant and is
		Cancelled (which also frees up its slot in the 2-per-month quota).

		Written with db_set: validate() only allows an Approved leave to move to
		Cancelled, and a Pending Short Leave must be retired here too.

		Returns the cancelled Short Leave's name, or None if there was nothing to
		override (so callers such as the attendance re-run can count / report it).
		"""
		if self.status == "Cancelled" or not self.half_day:
			return None

		other = self._same_period_conflict(self.half_day_date, want_short_leave=True)
		if not other:
			return None

		short = frappe.get_doc("OTPL Leave", other)
		short.flags.ignore_permissions = True
		short.db_set("status", "Cancelled", update_modified=False)
		short.status = "Cancelled"

		note = (
			"Short Leave {0} was cancelled: Half Day leave {1} was applied for the same "
			"period ({2}) on {3}, so the employee is away for that whole half."
		).format(other, self.name, self.half_day_period, getdate(self.half_day_date))
		for doc in (short, self):
			try:
				doc.add_comment("Comment", text=note)
			except Exception:
				pass   # a comment is nice to have; never fail the override over it

		return other

	def _is_on_leave(self, employee):
		"""Check whether the given employee has an approved Leave Application
		covering this OTPL Leave's from_date."""
		if not employee or not self.from_date:
			return False
		return bool(
			frappe.db.exists(
				"Leave Application",
				{
					"employee": employee,
					"status": "Approved",
					"docstatus": 1,
					"from_date": ["<=", self.from_date],
					"to_date": [">=", self.from_date],
				},
			)
		)

	def on_update(self):
		"""
		Trigger sync to remote ERP when leave is saved with external manager
		"""
		# Everything below is system bookkeeping (Leave Applications, their
		# Leave Ledger Entries, attendance refresh), not the approver's own
		# action. ERPNext creates Leave Ledger Entries without
		# ignore_permissions, so an approver with no HR role would hit a
		# PermissionError mid-approval — run it as the system user instead.
		# The Leave Applications are still recorded in the approver's name.
		self.flags.acting_user = frappe.session.user
		with as_system_user():
			self._process_update()

	def _process_update(self):
		# A Half Day supersedes a Short Leave already applied for the same period.
		# Retire it before the day's Leave Applications are built, so nothing is
		# derived from a Short Leave that is about to be cancelled.
		self.override_short_leave_with_half_day()

		# Captured up front: merging a half-day pair (inside
		# create_leave_applications) flips self.status to Cancelled in memory,
		# but the days still need their attendance refreshed.
		approved_now = self._is_approval_transition()

		# A leave approved late covers days whose attendance was already
		# processed. Clear those first — ERPNext refuses to submit a Leave
		# Application over a day already marked Present (e.g. no-check-in
		# employees are auto-marked Present). No commit here, so a failed
		# approval below rolls this back too.
		if approved_now:
			self.clear_past_attendance_before_approval()

		# Create Leave Applications FIRST, before anything commits.
		# This must run before push_leave_to_remote_erp(), which calls
		# frappe.db.commit() internally: if creation were done after that commit
		# and then failed, the OTPL Leave would already be persisted as "Approved"
		# with no Leave Application. By creating first, any failure here raises
		# before a commit happens, so Frappe rolls back the whole save (including
		# the status change) and the leave is not left approved without an application.
		self.create_leave_applications()

		# Push to remote ERP if external manager is set
		push_leave_to_remote_erp(self)

		# Handle status change to Cancelled
		if not self.get("__islocal"):
			doc_before_save = self.get_doc_before_save()
			if doc_before_save and doc_before_save.status != "Cancelled" and self.status == "Cancelled":
				self.cancel_linked_leave_applications()
				self.release_al_days()

		# Re-run the leave's past days (full day, half day or short leave) so
		# their attendance reflects the now-approved leave. Days from today on
		# are left to the daily job.
		if approved_now:
			self.refresh_processed_attendance_after_approval()

		# Approving / cancelling a leave changes the present-ish picture, which can
		# add or remove Travelling CL holiday-credit qualification for nearby
		# holidays. Reconcile those credits (and refresh the affected attendance)
		# in the background.
		self.reevaluate_travelling_cl_holiday_credits()

	def reevaluate_travelling_cl_holiday_credits(self):
		"""On an Approved or Cancelled transition, queue a Travelling CL holiday
		credit reconciliation over this leave's affected date range. Half-day /
		short-leave dates matter too — an approved half day counts as present-ish."""
		if self.get("__islocal"):
			return
		doc_before_save = self.get_doc_before_save()
		if not doc_before_save:
			return
		before, after = doc_before_save.status, self.status
		if after not in ("Approved", "Cancelled") or before == after:
			return

		dates = [
			self.from_date, self.to_date,
			self.get("approved_from_date"), self.get("half_day_date"),
		]
		dates = [getdate(d) for d in dates if d]
		if not dates:
			return

		try:
			from employee_self_service.employee_self_service.utils.travelling_cl_credit import (
				enqueue_reprocess,
			)
			enqueue_reprocess(self.employee, min(dates), max(dates))
		except Exception:
			frappe.log_error(
				title="Queue Travelling CL holiday credit re-eval failed: {0}".format(self.name),
				message=frappe.get_traceback(),
			)

	def _is_approval_transition(self):
		"""True when this save moves the leave into Approved."""
		if self.get("__islocal"):
			return False
		doc_before_save = self.get_doc_before_save()
		return bool(doc_before_save
			and doc_before_save.status != "Approved"
			and self.status == "Approved")

	def _past_leave_dates(self):
		"""The leave's days that are already over (strictly before today).

		Covers the approved range (falling back to the requested one) plus the
		half day date. Today and later are excluded: e.g. a 26–29 leave approved
		on the 28th yields only the 26th and 27th — the rest is still ahead of
		the daily attendance job.
		"""
		start = self.approved_from_date or self.from_date
		if self.short_leave:
			end = start
		else:
			end = self.approved_to_date or self.to_date
		if not (start and end):
			return []

		start, end = getdate(start), getdate(end)
		if self.half_day and self.half_day_date:
			start = min(start, getdate(self.half_day_date))
			end = max(end, getdate(self.half_day_date))
		end = min(end, add_days(getdate(nowdate()), -1))

		dates = []
		d = start
		while d <= end:
			dates.append(d)
			d = add_days(d, 1)
		return dates

	def clear_past_attendance_before_approval(self):
		"""Cancel + delete the attendance of this leave's past days, without
		committing, so the Leave Applications can be submitted over them and
		refresh_processed_attendance_after_approval rebuilds them."""
		from employee_self_service.employee_self_service.utils.rerun_attendance import (
			cancel_and_delete_existing_attendance,
		)
		for d in self._past_leave_dates():
			cancel_and_delete_existing_attendance(self.employee, d, commit=False)

	def refresh_processed_attendance_after_approval(self):
		"""Re-run this employee's attendance for the leave's past days after an
		approval that lands late — e.g. a leave for the 25th approved on the 28th.

		Applies to every leave kind:
		- Full day: the day becomes On Leave via its Leave Application, with the
		  stale check-in based remarks / late marks gone.
		- Half Day / Short Leave: no Leave Application, but the late / extra-late
		  thresholds shift, so the marks are recomputed against the new timing.

		Only days strictly before today are re-run (see _past_leave_dates); today
		and later belong to the daily job, and re-running a day with no check-ins
		yet would wrongly mark it Absent. Only this employee is touched.
		"""
		from employee_self_service.employee_self_service.utils.rerun_attendance import (
			rerun_attendance_for_employee_date,
		)
		for d in self._past_leave_dates():
			try:
				rerun_attendance_for_employee_date(self.employee, d)
			except Exception:
				frappe.log_error(
					title="Refresh attendance after leave approval failed: {0} {1}".format(self.name, d),
					message=frappe.get_traceback()
				)

	def create_leave_applications(self):
		if not self.get("__islocal"):
			doc_before_save = self.get_doc_before_save()
			if (
				doc_before_save
				and doc_before_save.status != "Approved"
				and self.status == "Approved"
			):
				# Short Leave is a within-day absence: the employee is still
				# present for the day, so it must NOT create a Leave Application
				# (which would generate "On Leave"/"Half Day" attendance and
				# overwrite the actual Present attendance). Short Leave is tracked
				# on the OTPL Leave only — daily attendance adjusts its thresholds
				# (get_approved_short_leave_period) and payroll counts it directly.
				#
				# A Half Day is handled the same way, but only for the half day
				# ITSELF: _create_regular_leave_applications carves half_day_date
				# out of the range, so any remaining full-leave days still get a
				# Leave Application. A single-day Half Day therefore creates none.
				if self.short_leave:
					return

				# Two approved half days on the SAME date add up to a whole day off.
				# They are replaced by ONE new full-day OTPL Leave (which does get a
				# real approved Leave Application) and both halves are cancelled. This
				# leave is one of them, so once merged there is nothing more to do here.
				if self.half_day:
					other = self._find_opposite_half_day()
					if other and merge_half_day_pair(self, frappe.get_doc("OTPL Leave", other)):
						return

				self._create_regular_leave_applications()

	def _find_opposite_half_day(self):
		"""The employee's other approved half-day leave on the same date, if any.

		Returns the OTPL Leave name whose half_day_period is the OPPOSITE half of
		this one (First Half vs Second Half) on the same half_day_date. Periods are
		normalised before comparison because the mobile app stores this field
		already translated for some locales (e.g. 'पहली छमाही').
		"""
		from employee_self_service.employee_self_service.utils.daily_attendance import (
			normalize_half_day_period,
		)

		period = normalize_half_day_period(self.half_day_period)
		if not (period and self.half_day_date):
			return None

		opposite = "Second Half" if period == "First Half" else "First Half"

		# Merging rewrites this record into a single full-day leave, so it is only
		# safe when BOTH leaves cover just that one day. A half day can also be the
		# first/last day of a longer leave (see _leave_application_range); collapsing
		# such a leave to one date would silently destroy its full-leave days. Those
		# stay unmerged — OTPL Payroll still counts the paired date as one full leave
		# day, so the money is right either way.
		if getdate(self.from_date) != getdate(self.to_date):
			return None

		for row in frappe.get_all(
			"OTPL Leave",
			filters={
				"name": ["!=", self.name],
				"employee": self.employee,
				"half_day": 1,
				"status": "Approved",
				"half_day_date": self.half_day_date,
			},
			fields=["name", "half_day_period", "from_date", "to_date"],
		):
			if normalize_half_day_period(row.half_day_period) != opposite:
				continue
			if getdate(row.from_date) != getdate(row.to_date):
				continue
			return row.name

		return None

	def _uses_checkin_based_attendance(self):
		"""True when this employee's attendance is computed from check-in / check-out
		against ESS Location rules (daily_attendance.determine_status).

		Only those employees can have a Half Day measured by punch times, so they
		are the only ones for whom the half day is carved out of the Leave
		Application. Workers, Field staff, Noida Drivers and no-check-in employees
		are processed by other paths (run_worker_attendance,
		_process_field_attendance, run_driver_attendance, auto-Present) that know
		nothing about half-day timing — for them the Leave Application is what
		produces the Half Day attendance, so it must keep being created.
		"""
		row = frappe.db.get_value(
			"Employee", self.employee, ["staff_type", "location", "no_check_in"]
		)
		if not row:
			return False

		staff_type, location, no_check_in = row

		if no_check_in:
			return False
		if staff_type in ("Worker", "Field"):
			return False
		if staff_type == "Driver" and location == "Noida":
			return False
		return True

	def _leave_application_range(self, from_date, to_date):
		"""Narrow an approved range to the days that still need a Leave Application.

		For check-in-based employees the half day itself never gets one: it is
		tracked on the OTPL Leave and processed as real attendance (Half Day
		status + late / early marks), so it is carved out of the range here.
		validate_half_day() guarantees the half day is the first or last day of
		the leave, so removing it always leaves one contiguous block.

		Returns (None, None) when nothing but the half day remains — i.e. the
		ordinary single-day Half Day, which creates no Leave Application at all.
		"""
		if not (self.half_day and self.half_day_date):
			return from_date, to_date

		# Employees whose attendance is not punch-based keep the old behaviour:
		# the Leave Application covers the half day and generates its attendance.
		if not self._uses_checkin_based_attendance():
			return from_date, to_date

		half_day_date = getdate(self.half_day_date)
		start, end = getdate(from_date), getdate(to_date)

		# Half day outside the approved range: the approver trimmed it away, so
		# the whole approved range is ordinary full-day leave.
		if not (start <= half_day_date <= end):
			return from_date, to_date

		if start == end:
			return None, None
		if half_day_date == start:
			return add_days(from_date, 1), to_date
		if half_day_date == end:
			return from_date, add_days(to_date, -1)

		# Mid-range half day is blocked by validate_half_day(); if a legacy
		# record slips through, keep the old behaviour rather than lose days.
		return from_date, to_date

	def _create_regular_leave_applications(self):
		from_date = self.approved_from_date
		to_date = self.approved_to_date

		if not (from_date and to_date):
			frappe.throw("Approved From Date and Approved To Date are required")

		from_date, to_date = self._leave_application_range(from_date, to_date)
		if not (from_date and to_date):
			# Nothing left but the half day — no Leave Application to create.
			return

		from_date, to_date = getdate(from_date), getdate(to_date)
		casual_leave = "Casual Leave"
		lwp = "Leave Without Pay"

		# Casual Leave is capped at MONTHLY_CL_CAP DAYS per calendar month (company
		# rule); every further full-day-leave day in that month is Leave Without Pay.
		# The annual CL allocation still bounds the running total. Both limits are
		# applied DAY BY DAY, so a leave that spans two months is capped in each
		# month independently. Days are grouped into contiguous Leave Applications,
		# broken at CL/LWP changes AND at month boundaries so every application stays
		# within one month (keeps the monthly accounting exact).
		MONTHLY_CL_CAP = 2.0
		# Workers and Field staff never spend CL on leave — it is kept for year-end
		# encashment — so every day they take is booked as Leave Without Pay (payroll
		# may still pay it from AL).
		staff_type = frappe.db.get_value("Employee", self.employee, "staff_type")
		if staff_type in CL_ENCASHMENT_ONLY_STAFF_TYPES:
			annual_cl_remaining = 0.0
		else:
			annual_cl_remaining = flt(get_leave_balance_on(
				employee=self.employee,
				leave_type=casual_leave,
				date=from_date,
				consider_all_leaves_in_the_allocation_period=True
			) or 0)

		# Business Line AL Rule employees (outside Site) use AL BEFORE CL. A full
		# day AL can cover stays on this OTPL Leave only (al_dates): AL is not an
		# ERPNext leave type, so it gets no Leave Application. Payroll pays it
		# from AL (Col N). CL, then LWP, is only used for the days AL cannot cover.
		from employee_self_service.employee_self_service.utils.al_policy import (
			al_available_for_booking, al_rule_active_on, is_al_rule_employee,
		)
		al_remaining = (al_available_for_booking(self.employee, exclude_otpl_leave=self.name)
		                if is_al_rule_employee(self.employee) else 0.0)
		al_dates = []

		month_cl_used = {}

		# Sundays / holidays inside the leave are not booked (holiday rule, rule 3):
		# they get no CL and no LWP, and payroll pays them if the person worked or
		# was on paid leave on the working day before or after. The Leave
		# Applications are broken around them (ERPNext would otherwise mark them
		# On Leave), so the 2 CL days a month go to working days. Empty when the
		# rule is off, and for people with AL, whose booking stays as it was.
		holidays_not_booked = self._holidays_not_booked(from_date, to_date)

		def _day_weight(d):
			# The half day counts as 0.5 of a leave day; every other day is 1.
			if self.half_day and self.half_day_date and getdate(self.half_day_date) == d:
				return 0.5
			return 1.0

		segments = []   # [leave_type, seg_start, seg_end]
		d = from_date
		while d <= to_date:
			if d in holidays_not_booked:
				d = add_days(d, 1)
				continue
			mkey = (d.year, d.month)
			if mkey not in month_cl_used:
				month_cl_used[mkey] = self._casual_leave_days_in_month(d)

			weight = _day_weight(d)
			# AL only for days on/after Settings > AL Rules Effective From.
			if weight == 1.0 and al_remaining >= 1.0 and al_rule_active_on(d):
				# Paid from AL in payroll. Only whole days: payroll never pays a
				# half-day leave from AL or CL (Col K deducts it either way).
				al_remaining -= 1.0
				al_dates.append(d)
				d = add_days(d, 1)
				continue
			elif (MONTHLY_CL_CAP - month_cl_used[mkey]) >= weight and annual_cl_remaining >= weight:
				dtype = casual_leave
				month_cl_used[mkey] += weight
				annual_cl_remaining -= weight
			else:
				dtype = lwp

			prev = segments[-1] if segments else None
			if (prev and prev[0] == dtype and prev[2] == add_days(d, -1)
					and (prev[2].year, prev[2].month) == mkey):
				prev[2] = d
			else:
				segments.append([dtype, d, d])
			d = add_days(d, 1)

		self._book_al_days(al_dates)

		for leave_type, seg_start, seg_end in segments:
			total_days = date_diff(seg_end, seg_start) + 1
			seg_half_day = 0
			seg_half_day_date = None
			if self.half_day and self.half_day_date and seg_start <= getdate(self.half_day_date) <= seg_end:
				total_days -= 0.5
				seg_half_day = 1
				seg_half_day_date = self.half_day_date
			self.make_leave_application(
				leave_type=leave_type,
				from_date=seg_start,
				to_date=seg_end,
				total_days=total_days,
				half_day=seg_half_day,
				half_day_date=seg_half_day_date
			)

	def _book_al_days(self, al_dates):
		"""Record the AL days on this OTPL Leave and mark today's / future ones On
		Leave now, as a Leave Application would. Past days are rebuilt by
		refresh_processed_attendance_after_approval, which finds them here."""
		from employee_self_service.employee_self_service.utils.al_policy import (
			create_al_attendance, format_al_dates,
		)
		if not self.meta.has_field("al_dates"):
			return
		self.db_set("al_dates", format_al_dates(al_dates) if al_dates else None, update_modified=False)
		self.db_set("al_days", len(al_dates), update_modified=False)
		today = getdate(nowdate())
		for d in al_dates:
			if d >= today:
				create_al_attendance(self.employee, d, self.name)

	def release_al_days(self):
		"""Undo _book_al_days when the leave is cancelled or deleted: drop the AL
		days' On Leave attendance, re-run the past ones so they show what really
		happened, and clear the AL fields (so the AL is free again)."""
		from employee_self_service.employee_self_service.utils.al_policy import parse_al_dates
		from employee_self_service.employee_self_service.utils.rerun_attendance import (
			cancel_and_delete_existing_attendance, rerun_attendance_for_employee_date,
		)
		if not self.get("al_dates"):
			return
		dates = parse_al_dates(self.al_dates)
		self.db_set("al_dates", None, update_modified=False)
		self.db_set("al_days", 0, update_modified=False)
		today = getdate(nowdate())
		for d in dates:
			try:
				if d < today:
					rerun_attendance_for_employee_date(self.employee, d)
				else:
					cancel_and_delete_existing_attendance(self.employee, d, commit=False)
			except Exception:
				frappe.log_error(
					title="Release AL day failed: {0} {1}".format(self.name, d),
					message=frappe.get_traceback(),
				)

	def _casual_leave_days_in_month(self, date):
		"""Casual Leave DAYS this employee has already taken in ``date``'s calendar
		month, from approved Leave Applications OTHER than this OTPL Leave's own.

		A cross-month application is counted only for the days that fall inside the
		month, and a half-day application contributes 0.5. Used to enforce the
		2-CL-days-per-month cap in ``_create_regular_leave_applications``.
		"""
		month_start = get_first_day(getdate(date))
		month_end = get_last_day(getdate(date))
		own_stamp = "Auto-created from OTPL Leave: {0}".format(self.name)

		rows = frappe.get_all(
			"Leave Application",
			filters={
				"employee": self.employee,
				"leave_type": "Casual Leave",
				"docstatus": 1,
				"from_date": ["<=", month_end],
				"to_date": [">=", month_start],
			},
			fields=["from_date", "to_date", "half_day", "half_day_date", "description"],
		)

		# A Casual Leave application booked before the holiday rule started can
		# still span a Sunday; that Sunday is not a CL day under the rule.
		not_booked = self._holidays_not_booked(month_start, month_end) if rows else set()

		total = 0.0
		for r in rows:
			if r.description == own_stamp:
				continue   # this leave's own applications (reprocessing) don't count
			s = max(getdate(r.from_date), month_start)
			e = min(getdate(r.to_date), month_end)
			days = date_diff(e, s) + 1
			days -= sum(1 for h in not_booked if s <= h <= e
			            and not (r.half_day and r.half_day_date and getdate(r.half_day_date) == h))
			if r.half_day and r.half_day_date and s <= getdate(r.half_day_date) <= e:
				days -= 0.5
			total += days
		return total

	def _is_half_day_in_range(self, start_date, end_date):
		from frappe.utils import getdate
		if self.half_day_date:
			return getdate(start_date) <= getdate(self.half_day_date) <= getdate(end_date)
		# If no specific half_day_date, assume it applies (e.g. single day case)
		return True

	def make_leave_application(self, leave_type, from_date, to_date, total_days, half_day=0, half_day_date=None):
		company = frappe.db.get_value("Employee", self.employee, "company")
		leave_app = frappe.new_doc("Leave Application")
		leave_app.employee = self.employee
		leave_app.leave_type = leave_type
		leave_app.from_date = from_date
		leave_app.to_date = to_date
		leave_app.total_leave_days = total_days
		leave_app.description = f"Auto-created from OTPL Leave: {self.name}"
		leave_app.status = "Approved"
		leave_app.company = company
		leave_app.half_day = half_day
		if half_day and half_day_date:
			leave_app.half_day_date = half_day_date

		self._allow_ledger_only_allocation(leave_app)

		# The only path allowed to create a Leave Application for a non-System
		# Manager (utils/leave_application_guard). It is created in the name of
		# whoever approved this OTPL Leave.
		leave_app.flags.from_otpl_leave = True
		leave_app.owner = self.flags.get("acting_user") or frappe.session.user

		# Set by back-office corrections (OTPL Leave Restructure): the record is
		# rebuilt silently, without ERPNext's leave status / approval emails.
		if self.flags.get("mute_leave_notifications"):
			mute_leave_application_notifications(leave_app)

		leave_app.insert(ignore_permissions=True)
		leave_app.submit()

		# Store reference to created leave application
		self.add_leave_application_reference(leave_app.name)
		return leave_app.name

	def _allow_ledger_only_allocation(self, leave_app):
		"""Let a Leave Application through when the balance exists as a Leave Ledger
		Entry but no Leave Allocation document covers the dates.

		ERPNext's validate_dates_across_allocation() demands a submitted Leave
		Allocation spanning the application dates. An employee whose Casual Leave
		balance was granted by OTPL Casual Leave Adjustment has that balance in the
		ledger ONLY — the adjustment deliberately posts a Leave Ledger Entry instead
		of a Leave Allocation, because ERPNext refuses an allocation overlapping an
		existing one. Without this, such an employee could never be given Casual
		Leave: every day would fall through to Leave Without Pay even though the
		balance is real and payroll honours it.

		The bypass is deliberately narrow — it applies only when NO allocation covers
		either end of the application (the exact case ERPNext rejects as "outside
		leave allocation period") AND the ledger balance actually covers the days
		requested. Every other validation, the balance check included, still runs.
		"""
		if leave_app.leave_type == "Leave Without Pay":
			return
		if frappe.db.get_value("Leave Type", leave_app.leave_type, "allow_negative"):
			return   # ERPNext skips the check itself in this case

		def _allocation_on(date):
			return frappe.db.sql("""select name from `tabLeave Allocation`
				where employee=%s and leave_type=%s and docstatus=1
				and %s between from_date and to_date""",
				(leave_app.employee, leave_app.leave_type, date))

		if _allocation_on(leave_app.from_date) or _allocation_on(leave_app.to_date):
			return   # a real allocation exists; leave ERPNext's check alone

		balance = flt(get_leave_balance_on(
			employee=leave_app.employee,
			leave_type=leave_app.leave_type,
			date=getdate(leave_app.from_date),
			consider_all_leaves_in_the_allocation_period=True
		) or 0)
		if balance >= flt(leave_app.total_leave_days):
			# Shadows the bound method on this instance only.
			leave_app.validate_dates_across_allocation = lambda: None

	def add_leave_application_reference(self, leave_app_name):
		"""Add leave application reference to the list"""
		existing_refs = self.leave_applications or ""
		refs_list = [ref.strip() for ref in existing_refs.split(",") if ref.strip()]

		if leave_app_name not in refs_list:
			refs_list.append(leave_app_name)
			self.leave_applications = ", ".join(refs_list)
			self.db_set("leave_applications", self.leave_applications, update_modified=False)

	def before_trash(self):
		"""Validate before deletion - only allow if status is Cancelled"""
		if self.status != "Cancelled":
			frappe.throw(
				"OTPL Leave can only be deleted if its status is 'Cancelled'. Please change the status to 'Cancelled' first.",
				title="Cannot Delete"
			)

	def on_trash(self):
		"""Delete all linked Leave Applications when OTPL Leave is deleted"""
		self.delete_linked_leave_applications()
		self.release_al_days()

	def on_cancel(self):
		"""Cancel all linked Leave Applications when OTPL Leave is cancelled"""
		with as_system_user():
			self.cancel_linked_leave_applications()
			self.release_al_days()

	def cancel_linked_leave_applications(self):
		"""Cancel all Leave Applications linked to this OTPL Leave"""
		if not self.leave_applications:
			return

		refs_list = [ref.strip() for ref in self.leave_applications.split(",") if ref.strip()]

		for leave_app_name in refs_list:
			try:
				if frappe.db.exists("Leave Application", leave_app_name):
					leave_app = frappe.get_doc("Leave Application", leave_app_name)
					if leave_app.docstatus == 1:  # If submitted
						leave_app.flags.ignore_permissions = True
						leave_app.cancel()
						frappe.msgprint(f"Cancelled Leave Application: {leave_app_name}")
			except Exception as e:
				frappe.log_error(f"Error cancelling Leave Application {leave_app_name}: {str(e)}")
				frappe.msgprint(f"Warning: Could not cancel Leave Application {leave_app_name}", alert=True)

	def delete_linked_leave_applications(self):
		"""Delete all Leave Applications linked to this OTPL Leave"""
		if not self.leave_applications:
			return

		refs_list = [ref.strip() for ref in self.leave_applications.split(",") if ref.strip()]

		for leave_app_name in refs_list:
			try:
				if frappe.db.exists("Leave Application", leave_app_name):
					leave_app = frappe.get_doc("Leave Application", leave_app_name)
					# Cancel first if submitted
					if leave_app.docstatus == 1:
						leave_app.flags.ignore_permissions = True
						leave_app.cancel()
					# Then delete
					leave_app.flags.ignore_permissions = True
					frappe.delete_doc("Leave Application", leave_app_name, ignore_permissions=True, force=True)
					frappe.msgprint(f"Deleted Leave Application: {leave_app_name}")
			except Exception as e:
				frappe.log_error(f"Error deleting Leave Application {leave_app_name}: {str(e)}")
				frappe.msgprint(f"Warning: Could not delete Leave Application {leave_app_name}", alert=True)


@frappe.whitelist()
def bulk_cancel_otpl_leaves(names):
	"""Bulk cancel OTPL Leaves from list view"""
	if isinstance(names, str):
		import json
		names = json.loads(names)

	for name in names:
		doc = frappe.get_doc("OTPL Leave", name)
		if doc.status != "Approved":
			frappe.throw(f"OTPL Leave {name} is not Approved. Only Approved leaves can be cancelled.")
		doc.status = "Cancelled"
		doc.save(ignore_permissions=True)

	frappe.db.commit()


def merge_half_day_pair(first, second):
	"""Replace two approved half-day leaves on the same date with ONE full-day leave.

	The employee filed two half days (First Half + Second Half) for the same date;
	together they are a whole day away. Rather than promote one of them, a NEW
	OTPL Leave is created for that date as an ordinary full-day leave, and BOTH
	halves are Cancelled with `merged_into` pointing at it. Each of the three
	records gets a comment naming the other two, so the history is obvious from
	any of them.

	The difference that matters: a half day deliberately creates NO Leave
	Application (it is only counted), but a full day is real leave — so the new
	leave goes through the normal path and DOES get an approved Leave Application
	consuming a full day of CL/LWP.

	Returns the new OTPL Leave's name, or None if the merge is not possible.
	Raises on failure — callers run this inside a savepoint.
	"""
	from employee_self_service.employee_self_service.utils.daily_attendance import (
		half_day_merge_supported,
	)

	# Without `merged_into` the halves cannot be marked as retired, and a
	# half-finished merge would leave the day with no leave at all. Leave the pair
	# alone — payroll still counts the date as one full leave day meanwhile.
	if not half_day_merge_supported():
		frappe.log_error(
			title="Half day pair merge skipped: schema not migrated",
			message=(
				"OTPL Leave has no `merged_into` column, so the half days on {0} for "
				"{1} were left unmerged. Run `bench migrate`."
			).format(first.half_day_date, first.employee)
		)
		return None

	merged_date = getdate(first.half_day_date)

	merged = frappe.new_doc("OTPL Leave")
	merged.employee = first.employee
	merged.employee_name = first.get("employee_name")
	merged.applicant_mobile_no = first.get("applicant_mobile_no")
	merged.alternate_mobile_no = first.get("alternate_mobile_no")
	merged.from_date = merged_date
	merged.to_date = merged_date
	merged.approved_from_date = merged_date
	merged.approved_to_date = merged_date
	merged.half_day = 0
	merged.short_leave = 0
	merged.total_no_of_days = 1
	merged.total_no_of_approved_days = 1
	merged.status = "Approved"
	merged.reason = (
		"Auto-created by merging two approved half-day leaves on {0}: "
		"{1} ({2}) and {3} ({4}).".format(
			merged_date,
			first.name, first.half_day_period or "?",
			second.name, second.half_day_period or "?",
		)
	)
	merged.approver = first.get("approver")
	merged.approver_name = first.get("approver_name")
	merged.approver_mobile_no = first.get("approver_mobile_no")

	# System-generated from two leaves that were ALREADY approved. Re-running
	# validate() would re-derive the approver chain and re-apply the "from date
	# cannot be in the past" rule — neither makes sense here, and both can throw
	# during a nightly attendance run.
	merged.flags.ignore_validate = True
	merged.flags.ignore_permissions = True
	merged.insert(ignore_permissions=True)

	# A full day is real leave, so unlike a half day it DOES get an approved
	# Leave Application (Casual Leave / LWP, exactly as any full-day leave).
	merged._create_regular_leave_applications()

	for half in (first, second):
		half.flags.ignore_permissions = True
		half.db_set("merged_into", merged.name, update_modified=False)
		half.db_set("status", "Cancelled", update_modified=False)
		# Keep the in-memory doc consistent: `first` may be mid-approval in its own
		# on_update, and later hooks read self.status.
		half.status = "Cancelled"
		half.merged_into = merged.name

	note = (
		"Half day {0} ({1}) and half day {2} ({3}) both fall on {4}, so they were "
		"merged into the single full-day leave {5}. Both half days are cancelled; "
		"{5} carries the Leave Application for the day."
	).format(
		first.name, first.half_day_period or "?",
		second.name, second.half_day_period or "?",
		merged_date, merged.name,
	)
	for doc in (merged, first, second):
		try:
			doc.add_comment("Comment", text=note)
		except Exception:
			pass   # a comment is nice to have; never fail the merge over it

	return merged.name


def mute_leave_application_notifications(leave_app):
	"""Stop this Leave Application instance from emailing the employee / approver
	on submit and cancel. Shadows the bound methods on this instance only."""
	leave_app.notify_employee = lambda *a, **k: None
	leave_app.notify_leave_approver = lambda *a, **k: None


def validate_leave_application_cancel(doc, method):
	"""
	Prevent direct cancellation of Leave Applications created from OTPL Leave.
	Users must change OTPL Leave status to Cancelled instead.
	"""
	# Deliberate detach by a maintenance script (e.g. the half-day Leave
	# Application cleanup), which removes the Leave Application while the OTPL
	# Leave itself stays Approved.
	if doc.flags.get("ignore_otpl_leave_link"):
		return

	# Check if this Leave Application was created from OTPL Leave
	if doc.description and "Auto-created from OTPL Leave:" in doc.description:
		# Extract OTPL Leave name from description
		otpl_leave_name = doc.description.split("Auto-created from OTPL Leave:")[-1].strip()

		# Check if OTPL Leave exists and its status
		if frappe.db.exists("OTPL Leave", otpl_leave_name):
			otpl_leave_status = frappe.db.get_value("OTPL Leave", otpl_leave_name, "status")

			# Prevent direct cancellation unless OTPL Leave is being cancelled or deleted
			if otpl_leave_status not in ["Cancelled"]:
				frappe.throw(
					f"This Leave Application was created from OTPL Leave: {otpl_leave_name}. "
					f"Please change the OTPL Leave status to 'Cancelled', which will automatically cancel all linked Leave Applications.",
					title="Cannot Cancel Directly"
				)