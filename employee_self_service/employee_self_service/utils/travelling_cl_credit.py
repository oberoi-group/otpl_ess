# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""Work-on-holiday CL credit.

Employees covered by a Business Line AL Rule (utils/al_policy.py) are skipped:
they earn AL for the worked holiday in payroll instead.

When an eligible employee is Present (full day) or Half Day on a QUALIFYING
holiday, that day is credited to their Casual Leave balance: +1 for a full day,
+0.5 for a half day. The holiday must pass the same qualifying rule payroll uses
(present-ish on at least one working day before AND after it). Drivers are
excluded (they earn a flat OT instead, in payroll) and so are Workers and Field
staff.

A holiday cannot qualify until the working days after it have attendance, so the
credit usually lands a few days after the holiday — the nightly backstop and
the attendance trigger both re-check it.

The credit is reconciled from Attendance: granted when the holiday shows Present /
Half Day, adjusted if that status changes, and reverted if the day is no longer
worked. A nightly job scans recent holidays as a backstop, and an Attendance
doc_event keeps it current for ad-hoc changes. Each (employee, holiday_date)
credit is recorded on a Travelling CL Holiday Credit; reconciliation never
double-credits.
"""

import frappe
from frappe.utils import getdate, add_days, nowdate, flt

CASUAL_LEAVE = "Casual Leave"
# Staff types that never earn the work-on-holiday CL: Drivers get a flat holiday
# OT in payroll instead, and Workers (every location) and Field staff are
# excluded by policy. Only Manager / Director / Staff (and the other office
# staff types) earn it.
EXCLUDED_STAFF_TYPES = ("Driver", "Field", "Worker")

# Staff types whose CL is an opening balance kept for year-end encashment: it is
# never spent on approved leave (OTPL Leave books those days as LWP and payroll
# leaves Col M at zero).
CL_ENCASHMENT_ONLY_STAFF_TYPES = ("Worker", "Field")
LOOKBACK_DAYS = 31    # nightly backstop scans holidays within this many days


def credit_travelling_cl_holidays():
	"""Scheduled entry point (nightly). Reconciles the work-on-holiday CL credit
	for every eligible employee with Present / Half Day attendance on a holiday in the
	recent window."""
	today = getdate(nowdate())
	window_start = add_days(today, -LOOKBACK_DAYS)
	window_end = add_days(today, -1)

	holiday_dates = frappe.db.sql_list(
		"""
		SELECT DISTINCT holiday_date FROM `tabHoliday`
		WHERE holiday_date BETWEEN %(s)s AND %(e)s
		""",
		{"s": window_start, "e": window_end},
	)
	if not holiday_dates:
		return "Work-on-holiday CL credit: no holidays in window {0}..{1}.".format(window_start, window_end)

	# Only attendance that falls ON a holiday date is a candidate.
	rows = frappe.db.sql(
		"""
		SELECT DISTINCT employee, attendance_date AS d
		FROM `tabAttendance`
		WHERE docstatus = 1
		  AND COALESCE(false_attendance, 0) = 0
		  AND status IN ('Present', 'Half Day')
		  AND attendance_date IN %(dates)s
		""",
		{"dates": tuple(holiday_dates)},
		as_dict=True,
	)

	credited = 0
	for r in rows:
		try:
			if reevaluate_holiday_credit(r.employee, getdate(r.d)):
				credited += 1
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title="Work-on-holiday CL credit failed: {0} {1}".format(r.employee, r.d),
				message=frappe.get_traceback(),
			)

	msg = "Work-on-holiday CL credit: {0} day(s) reconciled (window {1}..{2}).".format(
		credited, window_start, window_end
	)
	frappe.logger().info(msg)
	print(msg)
	return msg


def reevaluate_holiday_credits_for_range(employee, from_date, to_date):
	"""Reconcile the work-on-holiday CL credit for every holiday in
	[from_date, to_date] for this employee. Used by the event-driven triggers
	(leave / Travelling-CL changes that re-run attendance). Best-effort per
	holiday; meant to run in a background job so its per-holiday commit/rollback
	never touches the caller's transaction."""
	if not (employee and from_date and to_date):
		return
	emp = frappe.db.get_value("Employee", employee, ["holiday_list", "company"], as_dict=True)
	if not emp:
		return
	holiday_list = emp.holiday_list or _default_holiday_list(emp.company)
	if not holiday_list:
		return

	# get_all(pluck=...) does not exist on this Frappe version.
	holidays = [r[0] for r in frappe.get_all(
		"Holiday",
		filters={"parent": holiday_list, "holiday_date": ["between", [getdate(from_date), getdate(to_date)]]},
		fields=["holiday_date"], as_list=True,
	)]
	for d in holidays:
		try:
			if reevaluate_holiday_credit(employee, getdate(d)):
				frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title="Work-on-holiday CL credit re-eval failed: {0} {1}".format(employee, d),
				message=frappe.get_traceback(),
			)


def reevaluate_holiday_credit(employee, date):
	"""Reconcile the work-on-holiday CL credit for one (employee, holiday date) to
	the amount currently earned (0 / 0.5 / 1.0). Grants when newly earned, reverts
	when the day is no longer worked, and adjusts when the amount changes (e.g.
	Present <-> Half Day). Returns 'granted', 'reverted', 'adjusted', or None.
	Idempotent.

	The nightly backstop (short queue) and the attendance-triggered job (long
	queue) can reconcile the same holiday at the same moment; without a lock both
	read "no credit" and both grant, doubling the CL. So the Employee row is
	locked first, serialising every reconciliation for this employee until the
	caller commits."""
	date = getdate(date)
	if _earns_al_instead(employee, date):
		# Business Line AL Rule: this employee earns AL (in payroll) for a worked
		# holiday, not CL. Credits granted before the rule was set are left as
		# they are — neither re-granted nor reverted — and payroll gives no AL
		# for a holiday that already holds one.
		return None
	_lock_employee(employee)
	desired = _holiday_credit_amount(employee, date)
	active = _active_credit(employee, date)

	if desired > 0 and not active:
		return "granted" if _grant_credit(employee, date, desired) else None
	if active and desired <= 0:
		_revert_credit(active, employee, date)
		return "reverted"
	if active and desired > 0 and flt(active.get("leaves")) != desired:
		# Amount changed (Present <-> Half Day): revert the old, grant the new.
		_revert_credit(active, employee, date)
		return "adjusted" if _grant_credit(employee, date, desired) else "reverted"
	return None


def _earns_al_instead(employee, date):
	"""True when a Business Line AL Rule gives this employee AL in place of the
	work-on-holiday CL for a holiday on ``date`` (see utils/al_policy.py). A
	holiday before Settings > AL Rules Effective From still earns CL."""
	from employee_self_service.employee_self_service.utils.al_policy import (
		al_rule_active_on, is_al_rule_employee,
	)
	return al_rule_active_on(date) and is_al_rule_employee(employee)


def _lock_employee(employee):
	"""Row-lock the Employee until the current transaction ends, so concurrent
	holiday-credit reconciliations for the same employee run one at a time."""
	frappe.db.sql("SELECT name FROM `tabEmployee` WHERE name = %s FOR UPDATE", employee)


def _active_credit(employee, date):
	"""The live (non-reverted) Travelling CL Holiday Credit for (employee, date),
	or None.

	A locking read (FOR UPDATE), not a plain one: under REPEATABLE READ a plain
	SELECT can return the transaction's older snapshot and miss a credit another
	job committed while this one waited on _lock_employee."""
	rows = frappe.db.sql(
		"""
		SELECT name, leaves, leave_ledger_entry
		FROM `tabTravelling CL Holiday Credit`
		WHERE employee = %s AND holiday_date = %s AND status != 'Reverted'
		LIMIT 1
		FOR UPDATE
		""",
		(employee, getdate(date)),
		as_dict=True,
	)
	return rows[0] if rows else None


def _holiday_credit_amount(employee, date):
	"""CL earned by (employee, date): 1.0 if Present on the holiday, 0.5 if Half
	Day, else 0.0 — and 0.0 unless the holiday qualifies. Drivers never earn it (they get a flat OT in payroll instead),
	nor do Workers or Field staff, and it applies only on a holiday of the employee's holiday
	list."""
	emp = frappe.db.get_value(
		"Employee", employee,
		["staff_type", "holiday_list", "company"], as_dict=True,
	)
	if not emp or emp.staff_type in EXCLUDED_STAFF_TYPES:
		return 0.0

	holiday_list = emp.holiday_list or _default_holiday_list(emp.company)
	if not holiday_list or not _is_holiday(holiday_list, date):
		return 0.0

	att = frappe.db.get_value(
		"Attendance",
		{"employee": employee, "attendance_date": date, "docstatus": 1},
		["status", "false_attendance"], as_dict=True,
	)
	if not att or att.get("false_attendance"):
		return 0.0
	if att.status == "Present":
		amount = 1.0
	elif att.status == "Half Day":
		amount = 0.5
	else:
		return 0.0

	from employee_self_service.employee_self_service.doctype.otpl_payroll.otpl_payroll import (
		holiday_qualifies_for,
	)
	return amount if holiday_qualifies_for(employee, date) else 0.0


def _grant_credit(employee, date, amount):
	"""Create the CL Leave Ledger Entry (+``amount``) and its Travelling CL Holiday
	Credit record. Returns True if credited, False if no CL allocation covers the
	date."""
	lle = _credit_casual_leave(employee, date, amount)
	if not lle:
		# No Casual Leave allocation covering the date — cannot credit.
		frappe.log_error(
			title="Work-on-holiday CL credit skipped (no CL allocation): {0} {1}".format(employee, date),
			message="Employee has no submitted Casual Leave allocation covering {0}.".format(date),
		)
		return False

	doc = frappe.get_doc({
		"doctype": "Travelling CL Holiday Credit",
		"employee": employee,
		"holiday_date": date,
		"leaves": amount,
		"status": "Active",
		"leave_ledger_entry": lle,
	})
	doc.flags.ignore_permissions = True
	doc.insert(ignore_permissions=True)
	return True


def _revert_credit(credit, employee, date):
	"""Reverse a previously granted holiday credit by posting a Casual Leave Leave
	Ledger Entry for the negative of its amount (audit trail: the original stays)
	and marking the Travelling CL Holiday Credit record Reverted."""
	amount = flt(credit.get("leaves")) or 1.0
	rev = _reverse_casual_leave(employee, date, credit.get("leave_ledger_entry"), amount)
	frappe.db.set_value(
		"Travelling CL Holiday Credit", credit["name"],
		{"status": "Reverted", "reversal_leave_ledger_entry": rev},
		update_modified=False,
	)


def _is_holiday(holiday_list, date):
	return bool(frappe.db.exists("Holiday", {"parent": holiday_list, "holiday_date": date}))


def _default_holiday_list(company):
	if not company:
		return None
	return frappe.db.get_value("Company", company, "default_holiday_list")


def _credit_casual_leave(employee, date, amount):
	"""Add +``amount`` to the employee's Casual Leave via a Leave Ledger Entry
	attached to their CL allocation, so get_leave_balance_on (and payroll) see the
	higher balance. Returns the Leave Ledger Entry name, or None if no CL
	allocation covers the date.

	The entry is stamped from_date = the holiday itself (to_date stays the
	allocation's end). ERPNext's get_leave_allocation_records only counts a ledger
	entry whose from_date <= as-on date <= to_date, so this makes the CL appear on
	the day it was earned and not a day earlier — with the allocation's own
	from_date the credit would back-date to the start of the allocation period and
	silently inflate every earlier balance / opening figure. It also lets the
	leave-balance report count it as an allocation in the period (that report only
	counts entries whose from_date falls inside the reported range)."""
	alloc = frappe.db.get_value(
		"Leave Allocation",
		{
			"employee": employee,
			"leave_type": CASUAL_LEAVE,
			"docstatus": 1,
			"from_date": ["<=", date],
			"to_date": [">=", date],
		},
		["name", "from_date", "to_date"],
		as_dict=True,
	)
	if not alloc:
		return None

	lle = frappe.get_doc({
		"doctype": "Leave Ledger Entry",
		"employee": employee,
		"leave_type": CASUAL_LEAVE,
		"transaction_type": "Leave Allocation",
		"transaction_name": alloc.name,
		"leaves": amount,
		"from_date": getdate(date),
		"to_date": alloc.to_date,
		"is_carry_forward": 0,
		"is_expired": 0,
		"is_lwp": 0,
	})
	lle.flags.ignore_permissions = True
	lle.insert(ignore_permissions=True)
	lle.submit()
	return lle.name


def _reverse_casual_leave(employee, date, original_lle, amount):
	"""Post a -``amount`` Casual Leave Leave Ledger Entry against the same
	allocation the original credit used (falling back to the allocation covering
	the date). This pulls the balance back down while leaving the original entry in
	place as an audit trail. Returns the reversing Leave Ledger Entry name, or None
	if no allocation can be resolved."""
	alloc_name = from_d = to_d = None
	if original_lle and frappe.db.exists("Leave Ledger Entry", original_lle):
		row = frappe.db.get_value(
			"Leave Ledger Entry", original_lle,
			["transaction_name", "from_date", "to_date"], as_dict=True,
		)
		if row:
			alloc_name, from_d, to_d = row.transaction_name, row.from_date, row.to_date

	if not alloc_name:
		alloc = frappe.db.get_value(
			"Leave Allocation",
			{
				"employee": employee,
				"leave_type": CASUAL_LEAVE,
				"docstatus": 1,
				"from_date": ["<=", date],
				"to_date": [">=", date],
			},
			["name", "from_date", "to_date"],
			as_dict=True,
		)
		if not alloc:
			return None
		# Mirror _credit_casual_leave: the reversal is dated from the holiday, so
		# it cancels the credit from the same day the credit started counting.
		alloc_name, from_d, to_d = alloc.name, getdate(date), alloc.to_date

	lle = frappe.get_doc({
		"doctype": "Leave Ledger Entry",
		"employee": employee,
		"leave_type": CASUAL_LEAVE,
		"transaction_type": "Leave Allocation",
		"transaction_name": alloc_name,
		"leaves": -amount,
		"from_date": from_d,
		"to_date": to_d,
		"is_carry_forward": 0,
		"is_expired": 0,
		"is_lwp": 0,
	})
	lle.flags.ignore_permissions = True
	lle.insert(ignore_permissions=True)
	lle.submit()
	return lle.name


@frappe.whitelist()
def backfill_credit_ledger_dates():
	"""One-off repair: re-date existing work-on-holiday credit Leave Ledger
	Entries from the allocation's from_date to the holiday itself.

	Credits granted before the dating fix carry the CL allocation's from_date, so
	the leave shows up from the start of the allocation period rather than the day
	it was earned: every balance dated before the holiday is inflated, and the
	leave-balance report never counts the credit as an allocation of the period.

	A credit and its reversal are re-dated together, so a reverted credit stays
	net-zero on every date. Idempotent."""
	moved = 0
	skipped = 0
	credits = frappe.get_all(
		"Travelling CL Holiday Credit",
		fields=["name", "holiday_date", "status", "leave_ledger_entry", "reversal_leave_ledger_entry"],
	)
	for c in credits:
		holiday = getdate(c.holiday_date)
		entries = [e for e in (c.leave_ledger_entry, c.reversal_leave_ledger_entry) if e]
		if c.status == "Reverted" and not c.reversal_leave_ledger_entry:
			# Moving the credit alone would leave the reversal behind and open a
			# window where the balance is wrong. Leave the pair untouched.
			skipped += 1
			continue

		for name in entries:
			row = frappe.db.get_value(
				"Leave Ledger Entry", name, ["from_date", "to_date"], as_dict=True
			)
			# Gone (e.g. the allocation was cancelled, which hard-deletes its
			# ledger entries), already correct, or the holiday falls outside the
			# entry's own span — nothing safe to do.
			if not row or getdate(row.from_date) == holiday or not (
				getdate(row.from_date) <= holiday <= getdate(row.to_date)
			):
				continue
			frappe.db.set_value(
				"Leave Ledger Entry", name, "from_date", holiday, update_modified=False
			)
			moved += 1

	msg = "Work-on-holiday CL credit: re-dated {0} ledger entr(ies), skipped {1} credit(s).".format(
		moved, skipped
	)
	frappe.logger().info(msg)
	print(msg)
	return msg


# ---------------------------------------------------------------------------
# Event-driven reconciliation
# ---------------------------------------------------------------------------

def reprocess_period(employee, from_date, to_date):
	"""Background reconciliation after a leave is approved/cancelled or a Travelling
	CL is approved late:

	1. Re-run attendance for the affected days that were ALREADY processed — a
	   cancelled leave day reverts to Present / Absent, an approved leave day
	   becomes On Leave, and a Travelling-CL day with a now-approved out-of-location
	   punch becomes Present. Only days with an existing submitted Attendance are
	   touched, so future / unprocessed days are left to the daily job.
	2. Re-evaluate holiday credits in the ±3-day window around the change, granting
	   newly qualifying holidays and reverting ones that no longer qualify.

	Runs in its own transaction (background job), so the commits below never affect
	the document save that scheduled it."""
	if not (employee and from_date and to_date):
		return
	_rerun_attendance_range(employee, from_date, to_date)
	reevaluate_holiday_credits_for_range(employee, from_date, to_date)


def _rerun_attendance_range(employee, from_date, to_date):
	"""Re-run attendance for each already-processed day in [from_date, to_date].

	Capped at yesterday: submitting a Leave Application creates On Leave attendance
	for today / future days too, but those days are not over yet and belong to the
	daily job, so they must not be re-run here."""
	from employee_self_service.employee_self_service.utils.rerun_attendance import (
		rerun_attendance_for_employee_date,
	)
	d = getdate(from_date)
	end = min(getdate(to_date), add_days(getdate(nowdate()), -1))
	while d <= end:
		if frappe.db.exists(
			"Attendance",
			{"employee": employee, "attendance_date": d, "docstatus": 1},
		):
			try:
				rerun_attendance_for_employee_date(employee, d)
				frappe.db.commit()
			except Exception:
				frappe.db.rollback()
				frappe.log_error(
					title="Attendance re-run after leave/travel change failed: {0} {1}".format(employee, d),
					message=frappe.get_traceback(),
				)
		d = add_days(d, 1)


def enqueue_reprocess(employee, from_date, to_date):
	"""Queue reprocess_period after the current transaction commits, so the job
	sees the final leave/attendance state and its commits stay isolated from the
	caller. No-op if the range is incomplete."""
	if not (employee and from_date and to_date):
		return
	frappe.enqueue(
		"employee_self_service.employee_self_service.utils.travelling_cl_credit.reprocess_period",
		queue="long",
		enqueue_after_commit=True,
		employee=employee,
		from_date=str(getdate(from_date)),
		to_date=str(getdate(to_date)),
	)


def on_leave_application_change(doc, method=None):
	"""doc_event for Leave Application submit / cancel: a leave changes the day's
	attendance (On Leave <-> Present/Absent), which the Attendance trigger already
	reconciles, but re-running the leave's own days keeps a cancelled leave day
	from lingering as On Leave. Queue a reconciliation over the leave's range."""
	enqueue_reprocess(doc.employee, doc.from_date, doc.to_date)


def on_attendance_change(doc, method=None):
	"""doc_event for Attendance submit / cancel / update: (re)evaluate the
	work-on-holiday CL credit for an eligible employee, so a holiday marked
	Present/Half Day is credited and a reverted one is pulled back.

	The day itself may be the holiday, or a working day next to one whose
	attendance decides whether that holiday qualifies. Only holidays the
	employee actually worked (or already holds a credit for) near the date are
	queued, so ordinary days enqueue nothing."""
	employee = doc.get("employee")
	attendance_date = doc.get("attendance_date")
	if not (employee and attendance_date):
		return
	emp = frappe.db.get_value(
		"Employee", employee, ["staff_type", "holiday_list", "company"], as_dict=True,
	)
	if not emp or emp.staff_type in EXCLUDED_STAFF_TYPES:
		return
	from employee_self_service.employee_self_service.doctype.otpl_payroll.otpl_payroll import (
		QUALIFY_MARGIN_DAYS,
	)
	d = getdate(attendance_date)
	# Skip only when every holiday this day can affect falls under the AL Rule
	# (on/after its effective date); earlier holidays still earn CL.
	if _earns_al_instead(employee, add_days(d, -QUALIFY_MARGIN_DAYS)):
		return
	holiday_list = emp.holiday_list or _default_holiday_list(emp.company)
	if not holiday_list:
		return

	window = {"s": add_days(d, -QUALIFY_MARGIN_DAYS), "e": add_days(d, QUALIFY_MARGIN_DAYS)}
	holidays = set(frappe.db.sql_list(
		"""
		SELECT h.holiday_date FROM `tabHoliday` h
		WHERE h.parent = %(hl)s AND h.holiday_date BETWEEN %(s)s AND %(e)s
		  AND (
			EXISTS (SELECT 1 FROM `tabAttendance` a
			        WHERE a.employee = %(emp)s AND a.attendance_date = h.holiday_date
			          AND a.docstatus = 1 AND a.status IN ('Present', 'Half Day'))
			OR EXISTS (SELECT 1 FROM `tabTravelling CL Holiday Credit` c
			           WHERE c.employee = %(emp)s AND c.holiday_date = h.holiday_date
			             AND c.status != 'Reverted')
		  )
		""",
		dict(window, hl=holiday_list, emp=employee),
	))
	if _is_holiday(holiday_list, d):
		holidays.add(d)
	for h in holidays:
		enqueue_holiday_credit(employee, h)


def enqueue_holiday_credit(employee, date):
	"""Queue a single (employee, holiday date) credit reconciliation after commit,
	so it sees the final attendance state and its commit stays isolated from the
	caller's transaction."""
	if not (employee and date):
		return
	frappe.enqueue(
		"employee_self_service.employee_self_service.utils.travelling_cl_credit.reevaluate_holiday_credit",
		queue="long",
		enqueue_after_commit=True,
		employee=employee,
		date=str(getdate(date)),
	)


