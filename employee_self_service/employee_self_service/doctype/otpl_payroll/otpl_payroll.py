# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt
"""
OTPL Payroll
============

Generates the OTPL salary sheet for the period [from_date, to_date] for
employees matching the provided filters (Staff Type, Location, Business
Line of their Sales Order). The whole calculation is done in O(N) using
a handful of grouped SQL queries (no per-employee N+1 calls).

All formulas are taken from `salary_rules` sheet of the reference Excel
`salarysheet_otpl.xlsx`.
"""

from __future__ import unicode_literals

from collections import defaultdict
from calendar import monthrange
from datetime import timedelta, datetime, time
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, cstr, flt, formatdate, getdate, get_last_day, get_datetime

from employee_self_service.employee_self_service.utils.daily_attendance import (
	normalize_half_day_period,
)
from employee_self_service.employee_self_service.doctype.otpl_tds.otpl_tds import MONTHS
from employee_self_service.employee_self_service.utils.travelling_cl_credit import (
	CL_ENCASHMENT_ONLY_STAFF_TYPES,
)
from employee_self_service.employee_self_service.utils import al_policy


# Constants from the salary spec
ESIC_GROSS_LIMIT = 21000.0
ESIC_EMPLOYEE_RATE = 0.0075
ESIC_EMPLOYER_FACTOR = 3.25 / 0.75
PF_EMPLOYEE_RATE = 0.12
PF_EMPLOYER_FACTOR = 13.0 / 12.0
WORKER_HARIDWAR_INCENTIVE = 200.0
# Per-present-day hours treated as standard (anything above counts as OT).
STD_HOURS_PER_DAY = 8.0
# Salary hours used to compute the per-hour rate for OT.
SALARY_HOURS_PER_DAY = 8.0
# Hours of the working day an approved leave already accounts for, so OT does
# not charge them a second time. They match the attendance timing rules: a half
# day leave frees half the 8-hour day (shift edge ± 4h30m incl. the break), a
# short leave 2 hours (daily_attendance.adjust_thresholds_for_short_leave).
HALF_DAY_LEAVE_HOURS = SALARY_HOURS_PER_DAY / 2.0
SHORT_LEAVE_HOURS = 2.0

# --- Holiday qualifying ("sandwich") rule -----------------------------------
# A holiday is earned when the employee was present around it. The window is
# counted in WORKING days, NOT calendar days: OTHER HOLIDAYS are stepped over
# rather than consuming a slot, so the walk always lands on three days the
# employee was rostered to work.
#
# Holidays are the ONLY thing skipped. A day of leave is a working day the
# employee did not work: it uses up one of the three slots and does not count as
# presence — so three straight days of leave next to a holiday disqualify it.
QUALIFY_WORKING_DAYS = 3
# Hard cap on how far (in calendar days) the walk may travel to collect those
# working days. It doubles as the margin of neighbouring-month attendance and
# holiday data that is fetched, so a holiday at the edge of the period is still
# judged against real data rather than an empty window. Only holidays are
# skipped, so this only has to clear the longest run of consecutive holidays.
QUALIFY_MARGIN_DAYS = 21


def working_days_around(h, step, holidays_to_skip, n=QUALIFY_WORKING_DAYS):
	"""The next ``n`` (default ``QUALIFY_WORKING_DAYS``) working dates from ``h``,
	walking backwards (step=-1) or forwards (step=+1) over holidays.

	The walk gives up after ``QUALIFY_MARGIN_DAYS`` calendar days — the span
	for which neighbouring holiday / attendance data was fetched — and
	returns whatever it found, so it can never run off into dates it has no
	data for.
	"""
	found = []
	d = h
	for _ in range(QUALIFY_MARGIN_DAYS):
		d = d + timedelta(days=step)
		if d in holidays_to_skip:
			continue
		found.append(d)
		if len(found) == n:
			break
	return found


def holiday_window_qualifies(h, presentish_dates, holidays_to_skip):
	"""True when the employee was present-ish on at least one of the working
	days before holiday ``h`` AND on at least one of the working days after it.
	The one qualifying rule, shared by payroll (Col G / Col H) and the
	work-on-holiday CL credit (utils/travelling_cl_credit.py)."""
	before = working_days_around(h, -1, holidays_to_skip)
	after = working_days_around(h, 1, holidays_to_skip)
	return (any(d in presentish_dates for d in before)
	        and any(d in presentish_dates for d in after))


def holiday_qualifies_for(employee, h):
	"""Standalone qualifying check for one (employee, holiday), fetching the
	neighbouring holidays and present-ish days itself. Used by the
	work-on-holiday CL credit, which runs outside a payroll period."""
	h = getdate(h)
	margin = timedelta(days=QUALIFY_MARGIN_DAYS)
	holidays = _fetch_holidays_per_employee(
		[{"employee": employee}], h - margin, h + margin).get(employee, set())
	presentish = _fetch_presentish_in_window([employee], h - margin, h + margin).get(employee, set())
	return holiday_window_qualifies(h, presentish, holidays)


# --- Sundays and holidays next to leave and absent days (Amit, 23 Dec 2026) --
# From 1 Jan 2027 (holiday_rule.RULE_START; earlier periods and holidays keep
# the window rule). Col H no longer uses the 3-working-day
# window above for holidays. Only the LAST working day before the
# holiday and the FIRST working day after it count (other holidays stepped over):
#   * paid   - worked (present-ish) OR on paid leave (CL, or AL) on either day;
#   * unpaid - absent, Leave Without Pay, or not worked, on BOTH days;
#   * not decided - neither day paid it and the day after is not processed yet
#     (typically the first working day of next month): the payroll cannot be
#     submitted until it is.
# AL earned (Col G) and the work-on-holiday CL credit keep the old function.
def decide_holiday_by_neighbours(h, good_dates, is_known, holidays_to_skip):
	"""'paid', 'unpaid' or 'undecided' for holiday ``h``. ``good_dates`` are the
	days that pay it (worked or paid leave); ``is_known(d)`` says whether day ``d``
	has been decided (processed, or covered by leave)."""
	before = working_days_around(h, -1, holidays_to_skip, n=1)
	after = working_days_around(h, 1, holidays_to_skip, n=1)
	before = before[0] if before else None
	after = after[0] if after else None
	if before in good_dates or after in good_dates:
		return "paid"
	if all(d is None or is_known(d) for d in (before, after)):
		return "unpaid"
	return "undecided"

# --- Driver OT rule (hardcoded per business spec) --------------------------
# Duty ends at 19:30 and OT is ₹100 for each hour slot the checkout reaches
# after it — the hour does NOT have to be completed (client, 2026-12-02): a
# checkout at 19:31 already earns ₹100, at 20:31 ₹200, and so on:
#
#     up to 19:30   -> ₹0
#     19:31 – 20:30 -> ₹100
#     20:31 – 21:30 -> ₹200
#     21:31 – 22:30 -> ₹300
#     22:31 – 23:30 -> ₹400
#     after 23:30   -> ₹700 flat, and the hourly bands do NOT apply on top
#
# The bands apply whether the driver was local or out of station. A holiday the
# driver actually worked is a flat ₹700 instead of the day's bands, again local
# or out of station.
DRIVER_OT_FLAT = 700.0
# Flat OT for a holiday the driver actually worked. Paid for EVERY worked
# holiday, not only the ones that pass the qualifying (sandwich) rule. It is
# paid ON TOP of the day: a qualifying holiday the driver worked stays in Days
# Worked and is NOT netted back out.
DRIVER_HOLIDAY_OT = 700.0
# Value of each hourly band entered past the duty end.
DRIVER_OT_PER_HOUR = 100.0
# Flat allowance for a WORKING day the driver spent out of station. It is an
# allowance for being away, not overtime, so it stacks ON TOP of whatever the
# checkout earned that day — including the flat ₹700 for a post-23:30 punch-out
# (the "after 11.30 pm" rule cancels the hourly bands, not this). Holidays are
# out of scope: a worked holiday already pays its own flat rate, local or away.
DRIVER_OUT_OF_STATION_OT = 200.0
DRIVER_DUTY_END = time(19, 30)
# Absolute clock time past which the flat ₹700 applies, replacing the bands.
DRIVER_OT_MAX_AFTER = time(23, 30)
# Start of each hour slot after duty end, in order. A checkout past one earns
# another ₹100 (the slot only has to be started, not completed).
DRIVER_OT_HOUR_STARTS = (time(19, 30), time(20, 30), time(21, 30), time(22, 30))


def _driver_checkout_ot(checkout_dt, att_date):
	"""Driver OT for a single day's checkout time (hardcoded bands).

	₹100 for each hour slot STARTED after the 19:30 duty end:

	    <= 19:30 -> ₹0
	    <= 20:30 -> ₹100    (e.g. checkout 19:31)
	    <= 21:30 -> ₹200    (e.g. checkout 20:31)
	    <= 22:30 -> ₹300
	    <= 23:30 -> ₹400
	    >  23:30 -> ₹700    (flat; the bands do not apply as well)

	Applies to local and out-of-station days alike.

	Boundaries are computed as datetimes on ``att_date`` so a checkout after
	midnight (next-day timestamp) correctly lands in the after-23:30 band."""
	if not checkout_dt:
		return 0.0
	base = getdate(att_date)
	c = get_datetime(checkout_dt)

	def at(t):
		return get_datetime(datetime.combine(base, t))

	# Tested first: a next-day (post-midnight) timestamp is past every boundary.
	if c > at(DRIVER_OT_MAX_AFTER):
		return DRIVER_OT_FLAT
	hours = sum(1 for slot_start in DRIVER_OT_HOUR_STARTS if c > at(slot_start))
	return DRIVER_OT_PER_HOUR * hours


# -----------------------------------------------------------------------------
# DocType
# -----------------------------------------------------------------------------
class OTPLPayroll(Document):
	def validate(self):
		if getdate(self.from_date) > getdate(self.to_date):
			frappe.throw(_("From Date cannot be after To Date"))

		self.days_in_period = (getdate(self.to_date) - getdate(self.from_date)).days + 1
		self.title = _("Payroll {0} to {1}").format(self.from_date, self.to_date)
		self.validate_employees_active()
		self.validate_employees_joined_by_to_date()
		self.validate_all_active_employees_present()

		# Whenever the user (or the engine) edits rows manually, refresh the
		# net columns and the summary totals so the UI stays consistent with
		# the formulas in the spec.
		for row in self.employees:
			_recompute_row_nets(row)

		_set_totals(self)
		_sync_order_allocations(self)

	def validate_all_active_employees_present(self):
		"""Every Active employee matching this payroll's filters must be on it.

		Client rule (2026-11-16): no employee may be left off or deleted from the
		payroll. The filters (Company, Staff Type, Location, Business Line,
		Employee) stay usable, so "all" means all Active employees matching them -
		the same set Get Employees and Calculate Salary fetch. A new payroll with
		no rows yet is not checked; once the table is filled, removing anyone is
		refused on save and on submit. Inactive employees are not expected here
		(validate_employees_active refuses them).
		"""
		present = {r.employee for r in (self.get("employees") or []) if r.employee}
		if not present and self.docstatus == 0 and (
				self.is_new() or not frappe.db.exists("OTPL Payroll Detail", {"parent": self.name})):
			# A draft that has never been filled - nothing to protect yet.
			return
		filters = _build_employee_filter(frappe._dict(
			{k: self.get(k) for k in ("company", "staff_type", "location", "business_line", "employee", "to_date")}))
		expected = {
			r[0] for r in frappe.db.sql(
				"SELECT e.name FROM `tabEmployee` e WHERE {0}".format(filters["sql"]),
				filters["values"])
		}
		missing = sorted(expected - present)
		if missing:
			names = dict(frappe.db.sql(
				"SELECT name, employee_name FROM `tabEmployee` WHERE name IN %s", (tuple(missing),)))
			frappe.throw(
				_("Every active employee must be on the payroll; employees cannot be removed. "
				  "These active employees are missing - press Calculate Salary again to bring "
				  "them back (or set them Left on the Employee master if they have left):")
				+ "<br>" + "<br>".join("• {0} ({1})".format(e, (names.get(e) or "").strip()) for e in missing),
				title=_("Employees Missing From Payroll"))

	@frappe.whitelist()
	def remove_joined_after_employees(self):
		"""Remove Late Joiners button: take off rows for employees whose Date of
		Joining is after To Date and save. Returns who was removed."""
		if self.docstatus != 0:
			frappe.throw(_("Only a draft payroll can be changed."))
		emp_ids = list({r.employee for r in self.employees if r.employee})
		late = {r[0] for r in frappe.db.sql(
			"SELECT name FROM `tabEmployee` WHERE name IN %s AND date_of_joining > %s",
			(tuple(emp_ids), getdate(self.to_date)))} if emp_ids else set()
		if not late:
			return []
		removed = sorted(late)
		self.set("employees", [r for r in self.employees if r.employee not in late])
		self.set("order_allocations", [r for r in (self.get("order_allocations") or [])
									   if r.employee not in late])
		for i, r in enumerate(self.employees, 1):
			r.idx = i
		self.save()  # validate recomputes totals and order allocations
		return removed

	def validate_employees_joined_by_to_date(self):
		"""Refuse rows for employees whose Date of Joining is after To Date.

		Get Employees and Calculate Salary already leave them out; this catches
		a row added by hand, an older draft, or a To Date moved earlier.
		"""
		emp_ids = list({r.employee for r in (self.get("employees") or []) if r.employee})
		if not emp_ids:
			return
		late = frappe.db.sql(
			"""SELECT name, employee_name, date_of_joining FROM `tabEmployee`
			   WHERE name IN %s AND date_of_joining > %s
			   ORDER BY date_of_joining, name""",
			(tuple(emp_ids), getdate(self.to_date)), as_dict=True)
		if late:
			frappe.throw(
				_("These employees join after this payroll's To Date {0} and cannot be on it. "
				  "Remove them, or press Calculate Salary again (it leaves them out):").format(
					formatdate(self.to_date))
				+ "<br>" + "<br>".join(
					"• {0} ({1}): joins {2}".format(e.name, (e.employee_name or "").strip(),
												   formatdate(e.date_of_joining))
					for e in late),
				title=_("Joining Date After Payroll Period"))

	def validate_employees_active(self):
		"""Only Active employees may be on the payroll.

		Get Employees and Calculate Salary already fetch Active staff only;
		this catches a row added by hand, an older draft, or an employee set
		to Left after being fetched.
		"""
		emp_ids = list({r.employee for r in (self.get("employees") or []) if r.employee})
		if not emp_ids:
			return
		inactive = frappe.db.sql(
			"""SELECT name, employee_name, status FROM `tabEmployee`
			   WHERE name IN %s AND IFNULL(status, '') != 'Active'
			   ORDER BY name""",
			(tuple(emp_ids),), as_dict=True)
		if inactive:
			frappe.throw(
				_("These employees are not Active. Press Calculate Salary again (it only "
				  "picks Active employees), or set them Active on the Employee master:")
				+ "<br>" + "<br>".join(
					"• {0} ({1}): {2}".format(e.name, e.employee_name or "", e.status or "-")
					for e in inactive),
				title=_("Inactive Employees"))

	def before_submit(self):
		# Refuse before anything is written: on_submit rolls AL balances
		# forward and books the payroll.
		self.validate_rows_bookable()

	def validate_rows_bookable(self):
		"""Refuse to submit until every employee on the payroll is complete.

		All three are listed together so HR can fix them in one pass:
		* No business line - create_salary_entries would skip them silently, no
		  voucher and no payment request (Oct 2026: four employees, Rs 57,856).
		* No mobile number on the Employee master - needed for the salary slip.
		* Zero gross but days worked - a real person who would be paid nothing.
		* An external sales order (Sales Order Pull) used by an employee or their
		  check-ins that no Tranz Rail Sales Order links to - those days would be
		  costed to the dummy order.
		  Zero gross with no days worked is only reported after submit
		  (_zero_gross_warning): such rows book nothing.
		* A Sunday / holiday the holiday rule could not decide yet
		  (holidays_not_decided, e.g. the 31st when the 1st of next month is not
		  processed). Employees cannot be left off the payroll, so the whole
		  submit waits for it.
		"""
		rows = [r for r in (self.get("employees") or []) if r.employee]
		if not rows:
			return
		master = {
			e.name: e for e in frappe.get_all(
				"Employee", filters={"name": ["in", list({r.employee for r in rows})]},
				fields=["name", "cell_number"])
		}
		master_line = {
			r[0]: r[1] for r in frappe.db.sql(
				"SELECT e.name, {0} FROM `tabEmployee` e WHERE e.name IN %s".format(
					_business_line_sql()),
				(tuple({r.employee for r in rows}),))
		}

		no_line, no_mobile, zero_gross, not_decided = [], [], [], []
		for r in rows:
			label = "{0} ({1})".format(r.employee, (r.employee_name or "").strip())
			if (r.get("holidays_not_decided") or "").strip():
				not_decided.append(_("{0}: {1}").format(label, r.holidays_not_decided))
			if not r.business_line:
				no_line.append(label + (
					_(" - now set on the Employee master, run Calculate Salary again")
					if master_line.get(r.employee) else ""))
			if not ((master.get(r.employee) or {}).get("cell_number") or "").strip():
				no_mobile.append(label)
			if flt(r.gross_salary) <= 0 and flt(r.days_worked) > 0:
				zero_gross.append(_("{0}: worked {1} days").format(label, flt(r.days_worked)))

		# External (Oberoi Thermit) orders with no Tranz Rail Sales Order linked:
		# their days would silently fall to the default (dummy) order.
		no_link = [
			_("{0} - used by {1}").format(ext, ", ".join(sorted(emps)))
			for ext, emps in sorted(_unlinked_external_orders(
				[r.employee for r in rows], getdate(self.from_date), getdate(self.to_date)).items())
		]

		problems = []
		for heading, names in (
				(_("External sales order not linked to any Sales Order. Open the Tranz Rail "
				   "Sales Order for that job, set its External Sales Order, then Calculate "
				   "Salary again:"), no_link),
				(_("Business line not defined for these employees:"), no_line),
				(_("Mobile number not defined on the Employee master for these employees:"), no_mobile),
				(_("Gross salary is zero but these employees worked days, so they would be "
				   "paid nothing. Set the gross salary on the Employee master, then Calculate "
				   "Salary again:"), zero_gross),
				(_("Sunday / holiday not decided: the employee did not work, and was not on "
				   "paid leave, on the working day before it, and the working day after it is "
				   "not processed yet. Process that attendance, then Calculate Salary again:"),
				 not_decided)):
			if names:
				problems.append("<b>{0}</b><br>{1}".format(
					heading, "<br>".join("• " + n for n in names)))
		if problems:
			frappe.throw("<br><br>".join(problems), title=_("Payroll Cannot Be Submitted"))

	def on_submit(self):
		"""Persist the closing AL/CL into OTPL Employee Leave Balance so it
		becomes the opening for the next payroll run, then book the payroll
		into accounting.
		"""
		self.validate_no_overlapping_payroll()
		_persist_leave_balances(self)
		create_salary_entries(self)

	def validate_no_overlapping_payroll(self):
		"""An employee booked by two submitted payrolls for the same days would
		have their salary credited twice, and the payment request pays whatever
		the ledger holds."""
		emp_ids = [r.employee for r in self.employees if r.employee]
		if not emp_ids:
			return
		clashes = frappe.db.sql(
			"""SELECT d.employee, p.name
			   FROM `tabOTPL Payroll Detail` d
			   INNER JOIN `tabOTPL Payroll` p ON p.name = d.parent
			   WHERE p.docstatus = 1 AND p.name != %(name)s
			     AND p.from_date <= %(to_date)s AND p.to_date >= %(from_date)s
			     AND d.employee IN %(emps)s""",
			{"name": self.name, "from_date": self.from_date, "to_date": self.to_date,
			 "emps": tuple(emp_ids)},
			as_dict=True,
		)
		if clashes:
			frappe.throw(
				_("These employees are already on a submitted payroll for an overlapping "
				  "period; cancel that payroll or remove them here:")
				+ "<br><br>" + "<br>".join(
					"• {0} ({1})".format(c.employee, c.name) for c in clashes),
				title=_("Employee Already On Payroll"),
			)

	def on_cancel(self):
		"""Reverse the booking: cancel the journal entries this payroll posted
		and drop the draft payment requests raised from it."""
		# The vouchers point back here via otpl_ref_name, which would otherwise
		# block cancelling the payroll itself.
		self.ignore_linked_doctypes = ("Journal Entry", "Salary Payable Request", "GL Entry",
		                               "OTPL TDS", "OTPL TDS Detail")
		_restore_leave_balances(self)
		_cancel_payroll_bookings(self)
		_cancel_payroll_tds_entries(self)


# -----------------------------------------------------------------------------
# Whitelisted entry points (called from the JS)
# -----------------------------------------------------------------------------
@frappe.whitelist()
def get_employees(doc):
	"""Return the list of employees matching the doc's filters.

	Pure read-only; does no calculations.
	"""
	doc = frappe.parse_json(doc) if isinstance(doc, str) else doc
	filters = _build_employee_filter(doc)
	return _select_employees(filters["sql"], filters["values"])


def _business_line_sql():
	"""SQL expression resolving an employee's Business Line from their own
	``business_vertical`` (then ``external_business_vertical``), the same source
	the OTPL Leave approver flow uses. Sales Order is not used as a source.
	References the ``e`` alias, so callers must join Employee as ``e``.
	"""
	terms = []
	if frappe.db.has_column("Employee", "business_vertical"):
		terms.append("NULLIF(e.business_vertical, '')")
	if frappe.db.has_column("Employee", "external_business_vertical"):
		terms.append("NULLIF(e.external_business_vertical, '')")
	if not terms:
		return "NULL"
	return "COALESCE({0})".format(", ".join(terms))


def _external_orders_linked():
	"""True once Sales Order carries the External Sales Order link field."""
	return (frappe.db.has_column("Sales Order", "external_sales_order")
	        and frappe.db.has_column("Employee", "external_order"))


def _employee_sales_order_sql():
	"""SQL for an employee's default sales order (alias ``e``).

	An external employee (Employee.external_sales_order ticked) works an
	Oberoi Thermit order held in Employee.external_order, a Sales Order Pull.
	That is not a Tranz Rail Sales Order, so it is resolved to the Tranz Rail
	Sales Order whose External Sales Order field points at it. Orders are never
	matched by number: the same number can be a different job in each company.
	"""
	if not _external_orders_linked():
		return "e.sales_order"
	return """CASE WHEN IFNULL(e.external_sales_order, 0) = 1
		THEN (SELECT so.name FROM `tabSales Order` so
		      WHERE so.external_sales_order = e.external_order
		        AND IFNULL(e.external_order, '') != '' AND so.docstatus < 2
		      ORDER BY so.docstatus DESC, so.modified DESC LIMIT 1)
		ELSE e.sales_order END"""


def _external_order_map(external_orders):
	"""{Sales Order Pull name: Tranz Rail Sales Order} via the External Sales
	Order field. External orders with no linked Sales Order are absent."""
	external_orders = [x for x in set(external_orders) if x]
	if not external_orders or not _external_orders_linked():
		return {}
	rows = frappe.db.sql(
		"""SELECT external_sales_order, name FROM `tabSales Order`
		   WHERE external_sales_order IN %s AND docstatus < 2
		   ORDER BY docstatus, modified""",
		(tuple(external_orders),))
	return {ext: so for ext, so in rows}  # later (submitted, newest) wins


def _unlinked_external_orders(emp_ids, from_date, to_date):
	"""{external order: set(employees)} for external orders the payroll would
	use but that no Tranz Rail Sales Order is linked to - from the employee's
	own external order and from their IN check-ins in the period."""
	out = defaultdict(set)
	if not emp_ids or not _external_orders_linked():
		return out
	_fetch_order_days(emp_ids, from_date, to_date, unlinked=out)
	for emp, ext in frappe.db.sql(
			"""SELECT name, external_order FROM `tabEmployee`
			   WHERE name IN %s AND IFNULL(external_sales_order, 0) = 1
			     AND IFNULL(external_order, '') != ''""", (tuple(emp_ids),)):
		if ext not in _external_order_map([ext]):
			out[ext].add(emp)
	return out


def _select_employees(where_sql, where_values):
	"""Internal helper: run the canonical employee SELECT used by payroll
	calculation. ``where_sql`` is appended after ``e.status='Active'``-style
	conditions already enforced by ``_build_employee_filter`` (or a raw
	predicate when fetching by explicit IDs).
	"""
	dummy_expr = "e.dummy_employee" if frappe.db.has_column("Employee", "dummy_employee") else "NULL"
	business_line_expr = _business_line_sql()
	return frappe.db.sql(
		"""
		SELECT
			e.name                              AS employee,
			e.employee_name                     AS employee_name,
			e.department                        AS department,
			e.staff_type                        AS staff_type,
			e.location                          AS location,
			{sales_order_expr}                  AS sales_order,
			e.uan_no                            AS uan_no,
			e.esi_number                        AS esic_no,
			e.advance_to_be_deducted            AS gross_salary,
			e.basic_salary                      AS basic_salary,
			COALESCE(e.no_validation, 0)        AS no_validation,
			-- PF/ESIC wage bands: for location='Site' these are sourced from a
			-- fixed ESS Location (esl_site) instead of the employee's own
			-- location, which has no wage band. Sales Order OPAUT-00003 -> use
			-- "Haridwar" bands; any other sales order -> use "Noida" bands, or
			-- "Lucknow" bands when no "Noida" ESS Location exists.
			COALESCE(CASE WHEN e.location = 'Site' THEN esl_site.min_wages     ELSE esl.min_wages     END, 0) AS min_wages,
			COALESCE(CASE WHEN e.location = 'Site' THEN esl_site.max_wage_pf   ELSE esl.max_wage_pf   END, 0) AS max_wage_pf,
			COALESCE(CASE WHEN e.location = 'Site' THEN esl_site.max_wage_esic ELSE esl.max_wage_esic END, 0) AS max_wage_esic,
			COALESCE(esl.late_count_for_half_day, 3) AS late_count_for_half_day,
			COALESCE(esl.late_count_for_full_day, 5) AS late_count_for_full_day,
			COALESCE(esl.treat_late_as_half_day_after, 5) AS treat_late_as_half_day_after,
			COALESCE(e.no_validation_base_salary, 0) AS no_validation_base_salary,
			{tada_expr}                         AS daily_tada,
			{hra_expr}                          AS hra_amount,
			{conv_expr}                         AS conveyance_amount,
			{tel_expr}                          AS telephone_amount,
			{dummy_expr}                        AS dummy_employee,
			{business_line_expr}                AS business_line
		FROM `tabEmployee` e
		LEFT JOIN `tabESS Location` esl
			ON esl.name = e.location
		-- Fixed ESS Location used ONLY to source PF/ESIC wage bands for
		-- location='Site' employees (see the min_wages/max_wage_* CASEs above).
		-- OPAUT-00003 -> Haridwar; anything else (incl. NULL) -> Noida, falling
		-- back to Lucknow when the Noida ESS Location does not exist.
		LEFT JOIN `tabESS Location` esl_site
			ON esl_site.name = CASE
				WHEN e.sales_order = 'OPAUT-00003' THEN 'Haridwar'
				WHEN EXISTS (SELECT 1 FROM `tabESS Location` WHERE name = 'Noida') THEN 'Noida'
				ELSE 'Lucknow'
			END
		WHERE {where}
		ORDER BY e.employee_name ASC
		""".format(
			where=where_sql,
			tada_expr="COALESCE(e.daily_tada, 0)" if frappe.db.has_column("Employee", "daily_tada") else "0",
			hra_expr="COALESCE(e.hra_amount, 0)" if frappe.db.has_column("Employee", "hra_amount") else "0",
			conv_expr="COALESCE(e.conveyance_amount, 0)" if frappe.db.has_column("Employee", "conveyance_amount") else "0",
			tel_expr="COALESCE(e.telephone_amount, 0)" if frappe.db.has_column("Employee", "telephone_amount") else "0",
			dummy_expr=dummy_expr,
			business_line_expr=business_line_expr,
			sales_order_expr=_employee_sales_order_sql(),
		),
		where_values,
		as_dict=True,
	)


def _fetch_employees_by_ids(emp_ids):
	"""Fetch full employee data dicts for an explicit list of employee IDs,
	bypassing the doc-filter (used for dummy-employee parents that may not
	match the user's payroll filters)."""
	if not emp_ids:
		return []
	return _select_employees("e.name IN %(ids)s", {"ids": tuple(emp_ids)})


def _fetch_latest_gross_salary(emp_ids, as_on_date):
	"""Latest Employee Gross Salary (with date <= as_on_date) per employee.

	Returns ``{employee: {"amount": float, "date": date}}`` for employees that
	have such a record. Employees without one are absent from the dict, so the
	caller falls back to the Employee-level gross figure.
	"""
	if not emp_ids or not frappe.db.table_exists("Employee Gross Salary"):
		return {}

	rows = frappe.db.sql(
		"""
		SELECT employee, gross_salary_amount, `date`
		FROM `tabEmployee Gross Salary`
		WHERE employee IN %(emp_ids)s
		  AND `date` <= %(as_on)s
		  AND docstatus < 2
		ORDER BY `date` DESC, modified DESC
		""",
		{"emp_ids": tuple(emp_ids), "as_on": as_on_date},
		as_dict=True,
	)

	out = {}
	for r in rows:
		# First row per employee is the latest (date DESC, then most recently
		# modified as a tiebreaker for same-date records).
		if r.employee not in out:
			out[r.employee] = {"amount": flt(r.gross_salary_amount), "date": r.date}
	return out



def _apply_gross_override(employees, gross_override_map):
	"""Apply Employee Gross Salary records over the Employee-master figures.

	Basic salary has to move with the gross. The Employee Gross Salary form
	records only a gross amount, and the master's own convention is basic =
	gross / 2 (it holds for every active employee), so an override that raised
	the gross used to leave basic behind at the stale master figure. Basic is
	not merely displayed: it is the PF and ESIC base (within the ESS Location
	wage bands, and unless the employee carries no_validation), so a stale
	basic silently mis-states those deductions as well as the breakdown.
	"""
	for e in employees:
		if not e:
			continue
		override = gross_override_map.get(e["employee"])
		if not override:
			continue
		e["gross_salary"] = override["amount"]
		e["basic_salary"] = flt(override["amount"]) / 2.0


@frappe.whitelist()
def calculate_payroll(doc):
	"""Run the full salary calculation for the doc's filters.

	Returns the list of computed child rows. The JS dumps them into the
	`employees` table; the user can then `Save`.
	"""
	doc = frappe.parse_json(doc) if isinstance(doc, str) else doc
	from_date = getdate(doc.get("from_date"))
	to_date = getdate(doc.get("to_date"))

	if not from_date or not to_date:
		frappe.throw(_("From Date and To Date are required"))
	if from_date > to_date:
		frappe.throw(_("From Date cannot be after To Date"))

	days_in_period = (to_date - from_date).days + 1

	employees = get_employees(doc)
	if not employees:
		return {"rows": [], "log": ["No employees matched the filters."]}

	emp_ids = [e["employee"] for e in employees]

	# Dummy-employee parent mapping ----------------------------------------
	# If Employee X has dummy_employee = Y, then when payroll is run for Y,
	# Y's Col Q (payable_days) is taken from X's calculation (parent). All
	# other columns of Y are computed normally from Y's own basic/gross/etc.
	parent_of = _fetch_dummy_parents(emp_ids)

	# Include any out-of-batch parent employees so their payable_days can
	# be computed (their rows are NOT emitted unless already in the batch).
	extra_parent_ids = [p for p in set(parent_of.values()) if p not in set(emp_ids)]
	extra_emp_data = _fetch_employees_by_ids(extra_parent_ids) if extra_parent_ids else []
	all_emps = list(employees) + extra_emp_data
	all_ids = [e["employee"] for e in all_emps]
	employee_by_id = {e["employee"]: e for e in all_emps}

	# Gross salary override: prefer the latest Employee Gross Salary record with
	# date <= from_date; otherwise keep the Employee-level figure.
	gross_override_map = _fetch_latest_gross_salary(all_ids, from_date)
	_apply_gross_override(all_emps, gross_override_map)

	# Pull every dependency once, in O(N) grouped queries
	att_map = _fetch_attendance_aggregates(all_ids, from_date, to_date)
	lookahead_map = _fetch_lookahead_presentish(all_ids, to_date)
	lookbehind_map = _fetch_lookbehind_presentish(all_ids, from_date)
	leave_map = _fetch_approved_leaves(all_ids, from_date, to_date)
	travelling_map = _fetch_travelling_dates(all_ids, from_date, to_date)
	holidays_by_emp = _fetch_holidays_per_employee(all_emps, from_date, to_date)
	# Same holidays plus a margin either side. The qualifying walk steps OVER
	# holidays, so it must know about the ones just outside the period too —
	# otherwise a neighbouring-month holiday is mistaken for a working day.
	holiday_margin_by_emp = _fetch_holidays_per_employee(
		all_emps,
		from_date - timedelta(days=QUALIFY_MARGIN_DAYS),
		to_date + timedelta(days=QUALIFY_MARGIN_DAYS))
	balance_map = _fetch_leave_balances(all_ids)
	cl_balance_map = _fetch_cl_balances(all_ids, from_date)
	cl_generated_map = _fetch_holiday_cl_credits(all_ids, from_date, to_date)
	lwp_map = _fetch_lwp_leave_dates(all_ids, from_date, to_date)
	tds_map = _fetch_tds(all_ids, from_date)
	advance_map = _fetch_advance_balances(all_ids, from_date, to_date)
	payable_balance_map = _fetch_payroll_payable_balance(all_ids, to_date)
	al_eligible_emps = _fetch_al_eligible_employees(all_ids)
	al_eligible_bls = _fetch_al_eligible_business_lines()
	al_rule_emps = _fetch_al_rule_employees(all_emps, from_date)
	cl_credited_map = _fetch_cl_credited_holidays(all_ids, from_date, to_date)
	al_booked_map = _fetch_al_booked_dates(all_ids, from_date, to_date)
	holiday_rule_map = _fetch_holiday_rule_context(all_emps, from_date, to_date)

	# Memoize payable_days when an out-of-batch parent (or any parent) is
	# referenced via dummy_employee, so we never recompute it.
	payable_days_cache = {}

	def _payable_days_for(emp_id):
		if emp_id in payable_days_cache:
			return payable_days_cache[emp_id]
		emp_data = employee_by_id.get(emp_id)
		if not emp_data:
			return None
		parent_row = _calculate_employee(
			emp_data,
			from_date=from_date,
			to_date=to_date,
			days_in_period=days_in_period,
			att=att_map.get(emp_id, {}),
			lookahead_presentish=lookahead_map.get(emp_id, set()),
			lookbehind_presentish=lookbehind_map.get(emp_id, set()),
			leaves=leave_map.get(emp_id, {"full_leave_dates": set(), "half_leave_dates": set(), "short_leave_count": 0}),
			holiday_dates=holidays_by_emp.get(emp_id, set()),
			balance=balance_map.get(emp_id, {}),
			cl_balance=cl_balance_map.get(emp_id, 0.0),
			cl_generated=cl_generated_map.get(emp_id, 0.0),
			lwp_dates=lwp_map.get(emp_id, set()),
			neighbour_holidays=holiday_margin_by_emp.get(emp_id, set()),
			travelling_dates=travelling_map.get(emp_id, set()),
			tds=tds_map.get(emp_id, 0.0),
			advance=advance_map.get(emp_id, {"full": 0.0, "part": 0.0}),
			payable_balance=payable_balance_map.get(emp_id, 0.0),
			al_eligible=(emp_id in al_eligible_emps and emp_data.get("business_line") in al_eligible_bls),
			al_rule=(emp_id in al_rule_emps),
			cl_credited_holidays=cl_credited_map.get(emp_id, set()),
			al_booked_dates=al_booked_map.get(emp_id, set()),
			holiday_rule=holiday_rule_map.get(emp_id),
		)
		payable_days_cache[emp_id] = parent_row["payable_days"]
		return parent_row["payable_days"]

	rows = []
	log_lines = []

	for emp in employees:
		try:
			eid = emp["employee"]
			override = None
			if eid in parent_of:
				override = _payable_days_for(parent_of[eid])

			row = _calculate_employee(
				emp,
				from_date=from_date,
				to_date=to_date,
				days_in_period=days_in_period,
				att=att_map.get(eid, {}),
				lookahead_presentish=lookahead_map.get(eid, set()),
				lookbehind_presentish=lookbehind_map.get(eid, set()),
				leaves=leave_map.get(eid, {"full_leave_dates": set(), "half_leave_dates": set(), "short_leave_count": 0}),
				holiday_dates=holidays_by_emp.get(eid, set()),
				balance=balance_map.get(eid, {}),
				cl_balance=cl_balance_map.get(eid, 0.0),
				cl_generated=cl_generated_map.get(eid, 0.0),
				lwp_dates=lwp_map.get(eid, set()),
				neighbour_holidays=holiday_margin_by_emp.get(eid, set()),
				travelling_dates=travelling_map.get(eid, set()),
				tds=tds_map.get(eid, 0.0),
				advance=advance_map.get(eid, {"full": 0.0, "part": 0.0}),
				payable_balance=payable_balance_map.get(eid, 0.0),
				al_eligible=(eid in al_eligible_emps and (emp.get("business_line") in al_eligible_bls)),
				al_rule=(eid in al_rule_emps),
				cl_credited_holidays=cl_credited_map.get(eid, set()),
				al_booked_dates=al_booked_map.get(eid, set()),
				holiday_rule=holiday_rule_map.get(eid),
				payable_days_override=override,
				payable_days_source=parent_of.get(eid),
			)
			rows.append(row)
			if row.get("holidays_not_decided"):
				log_lines.append(
					"{0}: holiday(s) {1} not decided - the working day after is not processed "
					"yet; process it and Calculate Salary again before submitting".format(
						eid, row["holidays_not_decided"]))
		except Exception:
			frappe.log_error(
				title="OTPL Payroll calc error: {0}".format(emp["employee"]),
				message=frappe.get_traceback(),
			)
			log_lines.append("{0}: ERROR (see Error Log)".format(emp["employee"]))

	# Sales-order wise split of each row's payable days / salary, driven by
	# the order stamped on each day's Employee Checkin.
	unlinked = defaultdict(set)
	order_days_map = _fetch_order_days(emp_ids, from_date, to_date, unlinked=unlinked)
	allocations = _build_order_allocations(rows, order_days_map, log_lines)
	for ext, emps in sorted(unlinked.items()):
		log_lines.append(
			"External sales order {0} is not linked to any Sales Order (set External "
			"Sales Order on the Sales Order): {1}".format(ext, ", ".join(sorted(emps))))

	return {"rows": rows, "log": log_lines, "allocations": allocations}


def _fetch_dummy_parents(emp_ids):
	"""Return {child_emp: parent_emp} for any child in ``emp_ids`` that
	appears as another employee's ``dummy_employee``. Empty when the
	column doesn't exist."""
	if not emp_ids or not frappe.db.has_column("Employee", "dummy_employee"):
		return {}
	rows = frappe.db.sql(
		"""SELECT name AS parent, dummy_employee
		   FROM `tabEmployee`
		   WHERE dummy_employee IN %(ids)s
		     AND dummy_employee IS NOT NULL
		     AND dummy_employee != ''""",
		{"ids": tuple(emp_ids)},
		as_dict=True,
	)
	return {r.dummy_employee: r.parent for r in rows}


# -----------------------------------------------------------------------------
# Filter builder
# -----------------------------------------------------------------------------
def _build_employee_filter(doc):
	conditions = ["e.status = 'Active'"]
	values = {}

	if doc.get("company"):
		conditions.append("e.company = %(company)s")
		values["company"] = doc["company"]
	if doc.get("staff_type"):
		conditions.append("e.staff_type = %(staff_type)s")
		values["staff_type"] = doc["staff_type"]
	if doc.get("location"):
		conditions.append("e.location = %(location)s")
		values["location"] = doc["location"]
	if doc.get("business_line"):
		conditions.append("{0} = %(business_line)s".format(_business_line_sql()))
		values["business_line"] = doc["business_line"]
	if doc.get("employee"):
		conditions.append("e.name = %(employee)s")
		values["employee"] = doc["employee"]
	if doc.get("to_date"):
		# Someone who joins after the period ends has nothing to be paid for it.
		conditions.append("(e.date_of_joining IS NULL OR e.date_of_joining <= %(to_date)s)")
		values["to_date"] = getdate(doc["to_date"])

	return {"sql": " AND ".join(conditions), "values": values}


# -----------------------------------------------------------------------------
# Bulk fetchers (one SQL each)
# -----------------------------------------------------------------------------
def _fetch_attendance_aggregates(emp_ids, from_date, to_date):
	"""Per-employee aggregates for the period.

	Returns a dict keyed by employee with:
		processed_dates       set[date]   - any submitted att (excluding false)
		present_dates         set[date]   - submitted Present (excluding false)
		half_day_dates        set[date]   - submitted Half Day (excluding false)
		absent_dates          set[date]   - submitted Absent (excluding false)
		absent_no_punch_dates set[date]   - Absent with neither a check-in nor a
		                                    check-out on the record (Col L)
		late_count               int      - # days flagged late_entry or early_exit
		late_entry_count         int      - # days with late_entry checked
		early_exit_count         int      - # days with early_exit checked
		extra_late_entry_count   int      - # days with extra_late_entry checked
		extra_early_exit_count   int      - # days with extra_early_exit checked
		working_hours         float       - sum of Attendance.working_hours
	"""
	if not emp_ids:
		return {}

	# `custom_late_mark` is a site-specific custom field and may not exist
	# on every site (e.g. winamore). Fall back to literal 0 when absent.
	has_late_mark = frappe.db.has_column("Attendance", "custom_late_mark")
	late_mark_expr = "COALESCE(a.custom_late_mark, 0)" if has_late_mark else "0"
	has_working_hours = frappe.db.has_column("Attendance", "working_hours")
	working_hours_expr = "COALESCE(a.working_hours, 0)" if has_working_hours else "0"
	# Extra Late Entry / Extra Early Exit are newer custom checkboxes and may not
	# exist on every site; fall back to 0 when absent.
	has_extra_late = frappe.db.has_column("Attendance", "extra_late_entry")
	extra_late_expr = "COALESCE(a.extra_late_entry, 0)" if has_extra_late else "0"
	has_extra_early = frappe.db.has_column("Attendance", "extra_early_exit")
	extra_early_expr = "COALESCE(a.extra_early_exit, 0)" if has_extra_early else "0"
	has_checkin_time = frappe.db.has_column("Attendance", "checkin_time")
	checkin_time_expr = "a.checkin_time" if has_checkin_time else "NULL"
	# Forced Leave (Present, flagged by the daily job for an employee sent
	# home): paid as salary, but no TA/DA.
	forced_leave_expr = ("COALESCE(a.forced_leave, 0)"
	                     if frappe.db.has_column("Attendance", "forced_leave") else "0")

	rows = frappe.db.sql(
		"""
		SELECT
			a.employee,
			a.attendance_date,
			a.status,
			{late_mark_expr}                  AS late_mark,
			COALESCE(a.late_entry, 0)         AS late_entry,
			COALESCE(a.early_exit, 0)         AS early_exit,
			{extra_late_expr}                 AS extra_late_entry,
			{extra_early_expr}                AS extra_early_exit,
			{working_hours_expr}              AS working_hours,
			{checkin_time_expr}               AS checkin_time,
			a.checkout_time                   AS checkout_time,
			COALESCE(a.false_attendance, 0)   AS false_attendance,
			{forced_leave_expr}               AS forced_leave
		FROM `tabAttendance` a
		WHERE a.employee IN %(emp_ids)s
		  AND a.attendance_date BETWEEN %(from_date)s AND %(to_date)s
		  AND a.docstatus = 1
		""".format(late_mark_expr=late_mark_expr, working_hours_expr=working_hours_expr,
		           extra_late_expr=extra_late_expr, extra_early_expr=extra_early_expr,
		           checkin_time_expr=checkin_time_expr, forced_leave_expr=forced_leave_expr),
		{"emp_ids": tuple(emp_ids), "from_date": from_date, "to_date": to_date},
		as_dict=True,
	)

	out = defaultdict(lambda: {
		"processed_dates": set(),
		"present_dates": set(),
		"forced_leave_dates": set(),   # subset of present_dates: salary, no TA/DA
		"half_day_dates": set(),
		"absent_dates": set(),
		"absent_no_punch_dates": set(),
		"late_count": 0,
		"late_entry_count": 0,
		"early_exit_count": 0,
		"extra_late_entry_count": 0,
		"extra_early_exit_count": 0,
		"working_hours": 0.0,
		"false_attendance_count": 0,
		# date -> checkout datetime, for the Driver checkout-tier OT rule.
		"checkout_by_date": {},
	})

	for r in rows:
		if cint(r.false_attendance):
			out[r.employee]["false_attendance_count"] += 1
			continue
		bucket = out[r.employee]
		d = getdate(r.attendance_date)
		bucket["processed_dates"].add(d)
		if r.get("checkout_time"):
			bucket["checkout_by_date"][d] = get_datetime(r.checkout_time)
		if r.status == "Present":
			bucket["present_dates"].add(d)
			if cint(r.forced_leave):
				bucket["forced_leave_dates"].add(d)
		elif r.status == "Half Day":
			bucket["half_day_dates"].add(d)
		elif r.status == "Absent":
			bucket["absent_dates"].add(d)
			# Only an Absent with no punch at all is "absent without info". A
			# punch with the other half missing (e.g. forgot to check out) is
			# already an unpaid day via Days Worked, so it is not deducted again.
			if not r.get("checkin_time") and not r.get("checkout_time"):
				bucket["absent_no_punch_dates"].add(d)
		# Late / early marks: counted separately (their total drives the ESS
		# Location count rule). late_count is the per-day tally kept for info.
		if cint(r.late_entry):
			bucket["late_entry_count"] += 1
		if cint(r.early_exit):
			bucket["early_exit_count"] += 1
		if cint(r.late_entry) or cint(r.early_exit):
			bucket["late_count"] += 1
		# Extra Late / Early check marks drive the extra-late half-day deduction.
		if cint(r.extra_late_entry):
			bucket["extra_late_entry_count"] += 1
		if cint(r.extra_early_exit):
			bucket["extra_early_exit_count"] += 1
		bucket["working_hours"] += flt(r.working_hours)
		if r.status == "Half Day" and not flt(r.working_hours):
			bucket.setdefault("_unmeasured_half_days", set()).add(d)

	# A half-day leave's Leave Application marks the day "Half Day" itself, with
	# no hours, and the daily attendance job then skips the day — so the half the
	# employee actually worked never reaches working_hours, and OT was charged
	# for it. Measure those days from the punches instead: first IN to last OUT.
	# No lunch break is taken off — a half day (e.g. 09:00-13:00 / 09:30-13:30)
	# ends before the break (client, 2026-12-03).
	unmeasured = {e: b.pop("_unmeasured_half_days") for e, b in out.items()
	              if b.get("_unmeasured_half_days")}
	for emp, by_date in _checkin_hours(unmeasured).items():
		out[emp]["working_hours"] += sum(by_date.values())
		out[emp]["half_day_checkin_hours"] = by_date

	return out


def _checkin_hours(dates_by_emp):
	"""Worked hours per (employee, date) from Employee Checkin: first IN to last
	OUT. Used only for Half Day attendance, so the 30-minute lunch break that
	worker_attendance takes off a full day is NOT deducted: the half day ends
	before the break. Rejected punches are ignored. Returns {employee: {date:
	hours}} for dates with both."""
	out = defaultdict(dict)
	if not dates_by_emp:
		return out
	all_dates = set().union(*dates_by_emp.values())
	rejected = ("AND COALESCE(rejected, 0) = 0"
	            if frappe.db.has_column("Employee Checkin", "rejected") else "")
	rows = frappe.db.sql(
		"""SELECT employee, DATE(time) AS d, time, log_type FROM `tabEmployee Checkin`
		   WHERE employee IN %(emps)s AND DATE(time) BETWEEN %(f)s AND %(t)s {0}
		   ORDER BY employee, time""".format(rejected),
		{"emps": tuple(dates_by_emp), "f": min(all_dates), "t": max(all_dates)},
		as_dict=True,
	)
	punches = defaultdict(list)
	for r in rows:
		d = getdate(r.d)
		if d in dates_by_emp.get(r.employee, ()):
			punches[(r.employee, d)].append(r)
	for (emp, d), logs in punches.items():
		first_in = next((l.time for l in logs if l.log_type == "IN"), None)
		last_out = next((l.time for l in reversed(logs) if l.log_type == "OUT"), None)
		if not (first_in and last_out):
			continue
		hours = max((get_datetime(last_out) - get_datetime(first_in)).total_seconds() / 3600.0, 0)
		out[emp][d] = flt(hours, 2)
	return out


def _fetch_lookahead_presentish(emp_ids, to_date):
	"""Present-ish dates in the ``QUALIFY_MARGIN_DAYS`` calendar days AFTER ``to_date``.

	Used only to qualify holidays that fall at (or near) the end of the
	payroll period: their "3 working days following" window spills into the next
	month, so the attendance for those next-month days is needed to decide
	whether the holiday qualifies (Col G / Col H).

	The margin is wider than the 3 working days the rule asks for because the
	walk STEPS OVER holidays — a run of consecutive holidays right after the
	period pushes the third working day past the third calendar day.

	Returns dict employee -> set[date] (dates strictly after ``to_date``).
	"""
	return _fetch_presentish_in_window(
		emp_ids, to_date + timedelta(days=1), to_date + timedelta(days=QUALIFY_MARGIN_DAYS)
	)


def _fetch_lookbehind_presentish(emp_ids, from_date):
	"""Present-ish dates in the ``QUALIFY_MARGIN_DAYS`` calendar days BEFORE ``from_date``.

	The mirror image of ``_fetch_lookahead_presentish``: a holiday at (or near)
	the START of the payroll period has its "3 working days preceding" window in
	the previous month, so without this the employee's late-previous-month
	attendance is invisible and the holiday is wrongly disqualified (Col G /
	Col H).

	Returns dict employee -> set[date] (dates strictly before ``from_date``).
	"""
	return _fetch_presentish_in_window(
		emp_ids, from_date - timedelta(days=QUALIFY_MARGIN_DAYS), from_date - timedelta(days=1)
	)


def _fetch_travelling_dates(emp_ids, from_date, to_date):
	"""Dates in the period on which each employee was out of station, taken from
	approved Travelling CL requests (a request covers from_date..to_date).

	Only the Driver out-of-station allowance reads this today. A request that is
	still Pending — or was Rejected / Cancelled — is not out-of-station time: the
	allowance is paid on approval, like every other approved-leave-driven number
	in this file.

	Returns dict employee -> set[date].
	"""
	out = defaultdict(set)
	if not emp_ids:
		return out

	rows = frappe.db.sql(
		"""
		SELECT employee, from_date, to_date
		FROM `tabTravelling CL`
		WHERE employee IN %(emp_ids)s
		  AND status = 'Approved'
		  AND from_date IS NOT NULL
		  AND to_date IS NOT NULL
		  AND from_date <= %(to_date)s
		  AND to_date   >= %(from_date)s
		""",
		{"emp_ids": tuple(emp_ids), "from_date": from_date, "to_date": to_date},
		as_dict=True,
	)
	for r in rows:
		d = max(getdate(r.from_date), from_date)
		end = min(getdate(r.to_date), to_date)
		while d <= end:
			out[r.employee].add(d)
			d += timedelta(days=1)

	return out


def _fetch_presentish_in_window(emp_ids, window_start, window_end):
	"""Present-ish dates for each employee within [window_start, window_end].

	Mirrors the ``presentish_dates`` composition in the main calc
	(Present + Half Day attendance + approved half-day leaves); full-day
	leaves are intentionally excluded so a holiday sandwiched in leave does
	not qualify.

	Returns dict employee -> set[date].
	"""
	out = defaultdict(set)
	if not emp_ids:
		return out

	# Present / Half Day attendance (excluding false attendance)
	rows = frappe.db.sql(
		"""
		SELECT employee, attendance_date
		FROM `tabAttendance`
		WHERE employee IN %(emp_ids)s
		  AND attendance_date BETWEEN %(start)s AND %(end)s
		  AND docstatus = 1
		  AND status IN ('Present', 'Half Day')
		  AND COALESCE(false_attendance, 0) = 0
		""",
		{"emp_ids": tuple(emp_ids), "start": window_start, "end": window_end},
		as_dict=True,
	)
	for r in rows:
		out[r.employee].add(getdate(r.attendance_date))

	# Approved half-day leaves in the window: the employee worked the other half,
	# so the day is "present-ish". UNLESS both halves were approved — then they
	# were away all day, which is a full leave and NOT present-ish.
	lrows = frappe.db.sql(
		"""
		SELECT employee, half_day_date, half_day_period
		FROM `tabOTPL Leave`
		WHERE employee IN %(emp_ids)s
		  AND status = 'Approved'
		  AND COALESCE(half_day, 0) = 1
		  AND half_day_date BETWEEN %(start)s AND %(end)s
		""",
		{"emp_ids": tuple(emp_ids), "start": window_start, "end": window_end},
		as_dict=True,
	)

	half_periods = defaultdict(lambda: defaultdict(set))
	for r in lrows:
		if r.half_day_date:
			hd = getdate(r.half_day_date)
			out[r.employee].add(hd)
			period = normalize_half_day_period(r.half_day_period)
			if period:
				half_periods[r.employee][hd].add(period)

	for employee, by_date in half_periods.items():
		for d, periods in by_date.items():
			if len(periods) >= 2:
				out[employee].discard(d)

	return out


def _fetch_approved_leaves(emp_ids, from_date, to_date):
	"""Per-employee approved leave breakdown for the period.

	Returns dict employee -> {
		"full_leave_dates":  set[date]   # full-day approved leaves only
		"half_leave_dates":  set[date]   # half-day approved leaves
		"short_leave_count": int         # # of approved short leaves
	}

	Per observation #7 "approved leaves" used in CL/AL adjustment must not
	include half days or short leaves; they are surfaced separately.
	"""
	empty = lambda: {"full_leave_dates": set(), "half_leave_dates": set(), "short_leave_count": 0,
	                 "short_leave_dates": set()}
	out = defaultdict(empty)
	if not emp_ids:
		return out

	rows = frappe.db.sql(
		"""
		SELECT employee, approved_from_date, approved_to_date,
		       COALESCE(half_day, 0) AS half_day, half_day_date, half_day_period,
		       COALESCE(short_leave, 0) AS short_leave
		FROM `tabOTPL Leave`
		WHERE employee IN %(emp_ids)s
		  AND status = 'Approved'
		  AND approved_from_date IS NOT NULL
		  AND approved_to_date IS NOT NULL
		  AND approved_from_date <= %(to_date)s
		  AND approved_to_date   >= %(from_date)s
		  AND (
		        -- A Half Day / Short Leave deliberately creates NO Leave
		        -- Application (it is tracked on the OTPL Leave and deducted
		        -- here), so requiring one would silently drop every such record
		        -- and Col K would stop deducting for them entirely.
		        COALESCE(half_day, 0) = 1
		        OR COALESCE(short_leave, 0) = 1
		        -- A full-day leave with no Leave Application never materialised
		        -- (creation failed); it is not counted, as before.
		        OR leave_applications IS NOT NULL
		        -- ...unless its days are paid from AL: those are booked on the
		        -- OTPL Leave only and never get a Leave Application.
		        {al_clause}
		      )
		""".format(al_clause="OR COALESCE(al_days, 0) > 0"
		           if frappe.db.has_column("OTPL Leave", "al_days") else ""),
		{"emp_ids": tuple(emp_ids), "from_date": from_date, "to_date": to_date},
		as_dict=True,
	)

	# employee -> date -> set of normalised half-day periods approved on it.
	# Two OPPOSITE halves on one date mean the employee was away the whole day.
	half_periods = defaultdict(lambda: defaultdict(set))

	for r in rows:
		bucket = out[r.employee]

		# Per observation #7: half-day and short-leave records must NEVER
		# contribute to the full-day approved-leave count. They are surfaced
		# separately (half_leave_dates / short_leave_count) and consumed by
		# the Late Deduction column instead of the CL/AL adjustment.
		if cint(r.short_leave):
			bucket["short_leave_count"] += 1
			sd = getdate(r.approved_from_date)
			if from_date <= sd <= to_date:
				bucket["short_leave_dates"].add(sd)
			continue

		if cint(r.half_day):
			hd = getdate(r.half_day_date) if r.half_day_date else None
			if hd and from_date <= hd <= to_date:
				bucket["half_leave_dates"].add(hd)
				period = normalize_half_day_period(r.half_day_period)
				if period:
					half_periods[r.employee][hd].add(period)
			# A half-day leave application can still cover a multi-day range;
			# treat all OTHER dates of the range as full-day leaves. If
			# half_day_date is missing, the whole range collapses to a single
			# half-day (still excluded from full leaves) — never inflated.
			if hd:
				start = max(getdate(r.approved_from_date), from_date)
				end = min(getdate(r.approved_to_date), to_date)
				d = start
				while d <= end:
					if d != hd:
						bucket["full_leave_dates"].add(d)
					d += timedelta(days=1)
			continue

		start = max(getdate(r.approved_from_date), from_date)
		end = min(getdate(r.approved_to_date), to_date)
		d = start
		while d <= end:
			bucket["full_leave_dates"].add(d)
			d += timedelta(days=1)

	# First Half + Second Half approved on the same date = a whole day away. It is
	# a FULL leave day (1 day of CL/AL, added back via adj_cl/adj_al), not a half
	# day (0.5 in Col K) — the half_leave_dates set would otherwise collapse the
	# two records into one date and only ever deduct half of it.
	#
	# Approving the second half now replaces the pair with a single full-day OTPL
	# Leave (otpl_leave.merge_half_day_pair), so this only fires for pairs approved
	# BEFORE that change — which it corrects with no data migration.
	for employee, by_date in half_periods.items():
		for d, periods in by_date.items():
			if len(periods) >= 2:
				out[employee]["half_leave_dates"].discard(d)
				out[employee]["full_leave_dates"].add(d)

	return out


def _fetch_lwp_leave_dates(emp_ids, from_date, to_date):
	"""Dates in the period covered by an approved Leave Without Pay application.

	A full-day leave is normally added back to payable days out of the CL / AL
	balance (Col M / N). Leave Without Pay is by definition unpaid — OTPL Leave
	itself splits an application into CL + LWP once the CL balance runs out — so
	adjusting an LWP day from CL would both pay a day that was decided as unpaid
	and consume a CL the employee never spent. These dates are therefore removed
	from the adjustment count (they stay full-day leaves everywhere else).

	Returns dict employee -> set[date].
	"""
	out = defaultdict(set)
	if not emp_ids:
		return out
	rows = frappe.db.sql(
		"""
		SELECT la.employee, la.from_date, la.to_date
		FROM `tabLeave Application` la
		INNER JOIN `tabLeave Type` lt ON lt.name = la.leave_type
		WHERE la.employee IN %(emp_ids)s
		  AND la.docstatus = 1
		  AND COALESCE(lt.is_lwp, 0) = 1
		  AND la.from_date <= %(to_date)s
		  AND la.to_date   >= %(from_date)s
		""",
		{"emp_ids": tuple(emp_ids), "from_date": from_date, "to_date": to_date},
		as_dict=True,
	)
	for r in rows:
		d = max(getdate(r.from_date), getdate(from_date))
		end = min(getdate(r.to_date), getdate(to_date))
		while d <= end:
			out[r.employee].add(d)
			d += timedelta(days=1)
	return out


def _fetch_holidays_per_employee(employees, from_date, to_date):
	"""Returns dict employee -> set of holiday dates.

	One query per distinct holiday list (small set in practice).
	"""
	if not employees:
		return {}

	emp_ids = [e["employee"] for e in employees]
	hl_rows = frappe.db.sql(
		"""
		SELECT name, holiday_list
		FROM `tabEmployee`
		WHERE name IN %(emp_ids)s
		""",
		{"emp_ids": tuple(emp_ids)},
		as_dict=True,
	)
	emp_to_hl = {r.name: r.holiday_list for r in hl_rows}

	# Fallback to default holiday list if employee has none
	default_hl = frappe.db.get_value(
		"Company",
		frappe.defaults.get_user_default("Company") or
		frappe.db.get_value("Employee", emp_ids[0], "company"),
		"default_holiday_list",
	)

	holiday_lists = set(filter(None, emp_to_hl.values())) | ({default_hl} if default_hl else set())
	if not holiday_lists:
		return {emp: set() for emp in emp_ids}

	hl_dates = defaultdict(set)
	hrows = frappe.db.sql(
		"""
		SELECT parent, holiday_date
		FROM `tabHoliday`
		WHERE parent IN %(hls)s
		  AND holiday_date BETWEEN %(from_date)s AND %(to_date)s
		""",
		{"hls": tuple(holiday_lists), "from_date": from_date, "to_date": to_date},
		as_dict=True,
	)
	for r in hrows:
		hl_dates[r.parent].add(getdate(r.holiday_date))

	out = {}
	for emp in emp_ids:
		hl = emp_to_hl.get(emp) or default_hl
		out[emp] = set(hl_dates.get(hl, set()))
	return out


def _fetch_leave_balances(emp_ids):
	"""AL balance per employee (from OTPL Employee Leave Balance).

	This doctype tracks only Annual Leave (AL) for AL-eligible employees
	(Worker @ Site with an opening row). Casual Leave (CL) is sourced
	separately from Frappe's standard leave allocation - see
	``_fetch_cl_balances``.
	"""
	if not emp_ids:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT employee, al_balance, year_opening_al
		FROM `tabOTPL Employee Leave Balance`
		WHERE employee IN %(emp_ids)s
		""",
		{"emp_ids": tuple(emp_ids)},
		as_dict=True,
	)
	return {r.employee: dict(r) for r in rows}


def _fetch_holiday_cl_credits(emp_ids, from_date, to_date):
	"""Work-on-holiday Casual Leave credited to each employee WITHIN the period.

	``_fetch_cl_balances`` reads the balance as on the period's from_date, so CL
	earned by working a holiday mid-period is not in it — the credit ledger entry
	is dated on the holiday itself, and only shows up from the next period. This
	is the CL counterpart of ``al_generated``: it is added to Col O (Balance CL)
	so the leave earned this month is visible this month.

	Reverted credits are excluded. Returns dict employee -> leaves (1.0 per full
	day worked, 0.5 per half day).
	"""
	out = {e: 0.0 for e in emp_ids}
	if not emp_ids:
		return out
	if not frappe.db.table_exists("Travelling CL Holiday Credit"):
		return out
	rows = frappe.db.sql(
		"""
		SELECT employee, SUM(leaves) AS leaves
		FROM `tabTravelling CL Holiday Credit`
		WHERE employee IN %(emp_ids)s
		  AND status != 'Reverted'
		  AND holiday_date BETWEEN %(from_date)s AND %(to_date)s
		GROUP BY employee
		""",
		{"emp_ids": tuple(emp_ids), "from_date": from_date, "to_date": to_date},
		as_dict=True,
	)
	for r in rows:
		out[r.employee] = flt(r.leaves)
	return out


def _fetch_cl_balances(emp_ids, as_on_date):
	"""Casual Leave balance per employee, as of ``as_on_date``.

	Uses Frappe's standard ``get_leave_balance_on`` against leave type
	``Casual Leave`` - the same source OTPL Leave uses when splitting
	an application into CL + LWP.  Available for ALL employees regardless
	of AL eligibility.
	"""
	out = {e: 0.0 for e in emp_ids}
	if not emp_ids:
		return out
	try:
		from erpnext.hr.doctype.leave_application.leave_application import (
			get_leave_balance_on,
		)
	except Exception:
		return out
	for emp in emp_ids:
		try:
			# Match the standard "Leave Balance" report: balance as of the
			# given date, i.e. allocation − leaves taken strictly before
			# ``as_on_date``. Do NOT pass
			# ``consider_all_leaves_in_the_allocation_period=True`` — that
			# would also subtract leaves applied AFTER the payroll period
			# within the same allocation, which is not what payroll wants.
			bal = get_leave_balance_on(
				employee=emp,
				leave_type="Casual Leave",
				date=as_on_date,
			) or 0
			out[emp] = flt(bal)
		except Exception:
			out[emp] = 0.0
	return out


def _fetch_tds(emp_ids, from_date):
	"""Pick TDS amount from OTPL Employee Investment for the fiscal year of
	from_date. Falls back to 0 if missing.
	"""
	if not emp_ids:
		return {}

	fy = frappe.db.sql(
		"""
		SELECT name FROM `tabFiscal Year`
		WHERE %(d)s BETWEEN year_start_date AND year_end_date
		LIMIT 1
		""",
		{"d": from_date},
	)
	if not fy:
		return {}
	fy = fy[0][0]

	rows = frappe.db.sql(
		"""
		SELECT employee, tds_amount
		FROM `tabOTPL Employee Investment`
		WHERE employee IN %(emp_ids)s AND fiscal_year = %(fy)s
		""",
		{"emp_ids": tuple(emp_ids), "fy": fy},
		as_dict=True,
	)
	return {r.employee: flt(r.tds_amount) for r in rows}


def _fetch_advance_balances(emp_ids, from_date, to_date):
	"""Per-employee Full / Part advance ledger figures.

	**Col AA (Full Advance)** = GL balance on the configured full-advance
	account (``OTPL Accounting Settings.full_advance_salary_adjustment``)
	as on ``to_date``.

	**Col AB (Part Advance)** = sum, per employee, of submitted Journal
	Entry rows posted on the LAST DAY of the period's month where:
	  * Journal Entry ``purpose`` = "Part Advance Salary Adjustment"
	  * Journal Entry Account row has ``party_type`` = "Employee" and
	    ``party`` = the employee id
	The row-level amount taken is ``debit_in_account_currency +
	credit_in_account_currency`` (typically only one side is non-zero on
	the employee row).
	"""
	out = {e: {"full": 0.0, "part": 0.0} for e in emp_ids}
	if not emp_ids:
		return out

	# Part-advance JVs are posted on the last calendar day of the selected
	# payroll month (driven by from_date).
	month_end = get_last_day(from_date)

	settings = frappe.get_cached_doc("OTPL Accounting Settings", "OTPL Accounting Settings")
	full_acc = settings.get("full_advance_salary_adjustment")
	part_acc = settings.get("part_advance_salary_adjustment")

	# --- AA: party balance on full-advance account as of to_date
	if full_acc:
		from erpnext.accounts.utils import get_balance_on
		for emp in emp_ids:
			bal = get_balance_on(
				account=full_acc,
				date=to_date,
				party_type="Employee",
				party=emp,
			)
			out[emp]["full"] = max(flt(bal), 0.0)

	# --- AB: Part Advance Salary Adjustment JVs posted on the month-end
	if part_acc:
		rows = frappe.db.sql(
			"""
			SELECT jea.party AS employee,
			       SUM(ABS(COALESCE(jea.debit_in_account_currency, 0)
			             - COALESCE(jea.credit_in_account_currency, 0))) AS amt
			FROM `tabJournal Entry Account` jea
			JOIN `tabJournal Entry` je ON je.name = jea.parent
			WHERE je.docstatus = 1
			  AND je.posting_date = %(d)s
			  AND je.purpose = 'Part Advance Salary Adjustment'
			  AND jea.account = %(acc)s
			  AND jea.party_type = 'Employee'
			  AND jea.party IN %(emps)s
			GROUP BY jea.party
			""",
			{"emps": tuple(emp_ids), "acc": part_acc, "d": month_end},
			as_dict=True,
		)
		for r in rows:
			out[r.employee]["part"] = max(flt(r.amt), 0.0)

	return out


def _fetch_payroll_payable_balance(emp_ids, to_date):
	"""Party balance on the configured Payroll Payable account per employee as
	of ``to_date``. Used for Col AD (expenses).

	The ``get_balance_on`` result is returned as is (debit minus credit), so a
	NEGATIVE figure means the company owes the employee and a positive one
	means the employee owes the company. Col AD relies on that sign.
	"""
	out = {e: 0.0 for e in emp_ids}
	if not emp_ids:
		return out

	acc = frappe.db.get_value(
		"OTPL Accounting Settings", "OTPL Accounting Settings", "payroll_payable"
	)
	if not acc:
		return out

	from erpnext.accounts.utils import get_balance_on
	for emp in emp_ids:
		bal = get_balance_on(
			account=acc,
			date=to_date,
			party_type="Employee",
			party=emp,
		)
		out[emp] = flt(bal)
	return out


def _fetch_al_eligible_employees(emp_ids):
	"""Return the subset of ``emp_ids`` that have an opening row in
	``OTPL Employee Leave Balance``. Per observation #10, AL Generated/
	Adjustment/Closing AL are only computed for employees seeded there.
	"""
	if not emp_ids:
		return set()
	rows = frappe.db.sql(
		"""
		SELECT employee FROM `tabOTPL Employee Leave Balance`
		WHERE employee IN %(emps)s
		""",
		{"emps": tuple(emp_ids)},
	)
	return {r[0] for r in rows}


def _fetch_al_eligible_business_lines():
	"""Return the set of Business Line names that have the
	``al_eligible`` custom field checked. Per observation #12.
	"""
	if not frappe.db.has_column("Business Line", "al_eligible"):
		return set()
	rows = frappe.db.sql(
		"""SELECT name FROM `tabBusiness Line` WHERE COALESCE(al_eligible, 0) = 1"""
	)
	return {r[0] for r in rows}


def _fetch_al_rule_employees(emps, from_date=None):
	"""Employees outside Site (other than Field staff) whose Business Line +
	Location + Staff Type match a row of the Business Line's AL Rules table.
	They earn AL instead of work-on-holiday CL. See utils/al_policy.py.

	Nobody, for a payroll period that starts before Employee Self Service
	Settings > AL Rules Effective From: that month stays on the old rule."""
	if from_date and not al_policy.al_rule_active_on(from_date):
		return set()
	rules = al_policy.get_al_rules()
	if not rules:
		return set()
	return {
		e["employee"] for e in emps
		if al_policy.matches_al_rule(e.get("business_line"), e.get("location"),
		                             e.get("staff_type"), rules)
	}


def _fetch_al_booked_dates(emp_ids, from_date, to_date):
	"""Leave days in the period that OTPL Leave booked as paid from AL (its
	al_dates; they have no Leave Application). Per employee."""
	out = defaultdict(set)
	if not emp_ids or not frappe.db.has_column("OTPL Leave", "al_dates"):
		return out
	rows = frappe.db.sql(
		"""SELECT employee, al_dates FROM `tabOTPL Leave`
		   WHERE employee IN %(emps)s AND status = 'Approved' AND COALESCE(al_days, 0) > 0
		     AND approved_from_date <= %(t)s AND approved_to_date >= %(f)s""",
		{"emps": tuple(emp_ids), "f": from_date, "t": to_date},
	)
	for emp, dates in rows:
		for d in al_policy.parse_al_dates(dates):
			if from_date <= d <= to_date:
				out[emp].add(d)
	return out


def _fetch_cl_credited_holidays(emp_ids, from_date, to_date):
	"""Holidays in the period that already earned a live work-on-holiday CL
	credit, per employee. A rule-AL employee must not earn AL for the same
	holiday too (credits granted before their AL rule was set stay as CL)."""
	out = defaultdict(set)
	if not emp_ids or not frappe.db.table_exists("Travelling CL Holiday Credit"):
		return out
	rows = frappe.db.sql(
		"""SELECT employee, holiday_date FROM `tabTravelling CL Holiday Credit`
		   WHERE employee IN %(emps)s AND status != 'Reverted'
		     AND holiday_date BETWEEN %(f)s AND %(t)s""",
		{"emps": tuple(emp_ids), "f": from_date, "t": to_date},
	)
	for emp, d in rows:
		out[emp].add(getdate(d))
	return out


def _fetch_paid_leave_dates(emp_ids, start, end):
	"""Full days of paid leave per employee in [start, end]: days of a submitted,
	approved Leave Application whose type is not Leave Without Pay (in practice
	Casual Leave; the half day of a half-day application is left out, it is
	present-ish already), plus the days OTPL Leave booked as paid from AL
	(al_dates, which have no Leave Application). Used by the holiday rule to
	treat paid leave next to a Sunday like a worked day."""
	out = defaultdict(set)
	if not emp_ids:
		return out
	rows = frappe.db.sql(
		"""
		SELECT la.employee, la.from_date, la.to_date,
		       COALESCE(la.half_day, 0) AS half_day, la.half_day_date
		FROM `tabLeave Application` la
		INNER JOIN `tabLeave Type` lt ON lt.name = la.leave_type
		WHERE la.employee IN %(emp_ids)s
		  AND la.docstatus = 1
		  AND la.status = 'Approved'
		  AND COALESCE(lt.is_lwp, 0) = 0
		  AND la.from_date <= %(end)s
		  AND la.to_date   >= %(start)s
		""",
		{"emp_ids": tuple(emp_ids), "start": start, "end": end},
		as_dict=True,
	)
	for r in rows:
		half = getdate(r.half_day_date) if (cint(r.half_day) and r.half_day_date) else None
		d = max(getdate(r.from_date), start)
		last = min(getdate(r.to_date), end)
		while d <= last:
			if d != half:
				out[r.employee].add(d)
			d += timedelta(days=1)
	for emp, dates in _fetch_al_booked_dates(emp_ids, start, end).items():
		out[emp] |= dates
	return out


def _rule_holidays(holiday_dates):
	from employee_self_service.employee_self_service.utils.holiday_rule import rule_holidays
	return rule_holidays(holiday_dates or ())


def _fetch_holiday_rule_context(emps, from_date, to_date):
	"""Everything the holiday rule (decide_holiday_by_neighbours) needs beyond
	what payroll already fetches, per employee.

	Per employee:
	  paid_leave_dates  - paid leave in the period and QUALIFY_MARGIN_DAYS either
	                      side (_fetch_paid_leave_dates)
	  lwp_dates         - Leave Without Pay over the same window
	  last_processed    - last submitted (non-false) attendance date, up to
	                      QUALIFY_MARGIN_DAYS past to_date; a working day after
	                      it is not processed yet
	  date_of_joining   - no holiday before it is paid
	  last_working_day  - no holiday after it is paid: the relieving date, but
	                      only if the employee has worked no day after it (some
	                      active employees carry an old relieving date)
	"""
	from employee_self_service.employee_self_service.utils.holiday_rule import RULE_START

	emp_ids = [e["employee"] for e in emps if e]
	if not emp_ids:
		return {}
	# Periods ending before the rule's start date keep the old window rule,
	# even when calculated (or recalculated) later.
	if getdate(to_date) < RULE_START:
		return {}

	margin = timedelta(days=QUALIFY_MARGIN_DAYS)
	start, end = from_date - margin, to_date + margin
	paid = _fetch_paid_leave_dates(emp_ids, start, end)
	lwp = _fetch_lwp_leave_dates(emp_ids, start, end)

	last_processed = dict(frappe.db.sql(
		"""SELECT employee, MAX(attendance_date) FROM `tabAttendance`
		   WHERE employee IN %(emps)s AND docstatus = 1
		     AND COALESCE(false_attendance, 0) = 0
		     AND attendance_date BETWEEN %(f)s AND %(t)s
		   GROUP BY employee""",
		{"emps": tuple(emp_ids), "f": from_date, "t": end}))

	master = {
		r.name: r for r in frappe.db.sql(
			"""SELECT name, date_of_joining, relieving_date FROM `tabEmployee`
			   WHERE name IN %s""", (tuple(emp_ids),), as_dict=True)
	}
	relieved = [e for e, r in master.items() if r.relieving_date and getdate(r.relieving_date) <= end]
	worked_after = {}
	if relieved:
		worked_after = dict(frappe.db.sql(
			"""SELECT a.employee, MAX(a.attendance_date) FROM `tabAttendance` a
			   WHERE a.employee IN %(emps)s AND a.docstatus = 1
			     AND a.status IN ('Present', 'Half Day')
			     AND COALESCE(a.false_attendance, 0) = 0
			   GROUP BY a.employee""",
			{"emps": tuple(relieved)}))

	out = {}
	for emp in emp_ids:
		m = master.get(emp) or frappe._dict()
		last_working_day = None
		if emp in relieved:
			rd = getdate(m.relieving_date)
			last_worked = worked_after.get(emp)
			if not (last_worked and getdate(last_worked) > rd):
				last_working_day = rd
		lp = last_processed.get(emp)
		out[emp] = {
			"paid_leave_dates": paid.get(emp, set()),
			"lwp_dates": lwp.get(emp, set()),
			"last_processed": getdate(lp) if lp else None,
			"date_of_joining": getdate(m.date_of_joining) if m.get("date_of_joining") else None,
			"last_working_day": last_working_day,
		}
	return out


# -----------------------------------------------------------------------------
# Per-employee calculation
# -----------------------------------------------------------------------------
# -----------------------------------------------------------------------------
# Sales-order wise allocation
# -----------------------------------------------------------------------------
# Employee Salary Details carries this many sales_order_N / gross_salary_N pairs.
MAX_ORDER_SLOTS = 10


def _fetch_order_days(emp_ids, from_date, to_date, unlinked=None):
	"""Return {employee: {sales_order: worked_days}} for the period.

	The per-day sales order lives on Employee Checkin (`order`), which is
	stamped on the IN punch. A date is counted once per order even if the
	employee punched several times, and a date split across two orders
	contributes half a day to each so the per-employee total still equals
	the number of distinct days actually worked.

	An external employee's IN punch has no `order`; its Oberoi Thermit order
	sits in the text field `sales_order` as a Sales Order Pull name. That is
	resolved to the Tranz Rail Sales Order linked to it through the External
	Sales Order field. When none is linked the day counts for no order and,
	if ``unlinked`` (a defaultdict(set)) is given, is recorded there as
	{external order: employees}.
	"""
	if not emp_ids:
		return {}
	if not frappe.db.has_column("Employee Checkin", "order"):
		return {}

	use_external = _external_orders_linked() and frappe.db.has_column("Employee Checkin", "sales_order")
	rows = frappe.db.sql(
		"""
		SELECT employee, DATE(time) AS att_date, `order` AS sales_order, {ext} AS external_order
		FROM `tabEmployee Checkin`
		WHERE employee IN %(ids)s
		  AND DATE(time) BETWEEN %(from_date)s AND %(to_date)s
		  AND (IFNULL(`order`, '') != '' {ext_cond})
		GROUP BY employee, DATE(time), `order`, external_order
		""".format(
			ext="IF(IFNULL(`order`, '') = '' AND log_type = 'IN', sales_order, NULL)" if use_external else "NULL",
			ext_cond=("OR (log_type = 'IN' AND sales_order IN (SELECT name FROM `tabSales Order Pull`))"
			          if use_external else ""),
		),
		{"ids": tuple(emp_ids), "from_date": from_date, "to_date": to_date},
		as_dict=True,
	)
	ext_map = _external_order_map(r.external_order for r in rows if not r.sales_order)

	# employee -> date -> set(orders), so a day shared by two orders splits.
	by_emp_date = defaultdict(lambda: defaultdict(set))
	for r in rows:
		so = r.sales_order
		if not so and r.external_order:
			so = ext_map.get(r.external_order)
			if not so:
				if unlinked is not None:
					unlinked[r.external_order].add(r.employee)
				continue
		if so:
			by_emp_date[r.employee][r.att_date].add(so)

	out = {}
	for emp, dates in by_emp_date.items():
		tally = defaultdict(float)
		for _dt, orders in dates.items():
			share = 1.0 / len(orders)
			for so in orders:
				tally[so] += share
		out[emp] = dict(tally)
	return out


def _fetch_cost_centers_for_orders(sales_orders):
	"""Return {sales_order: cost_center} using the Cost Center.sales_order link."""
	if not sales_orders or not frappe.db.has_column("Cost Center", "sales_order"):
		return {}
	rows = frappe.db.sql(
		"""SELECT sales_order, name FROM `tabCost Center`
		   WHERE sales_order IN %(so)s AND IFNULL(sales_order, '') != ''""",
		{"so": tuple(sales_orders)},
		as_dict=True,
	)
	return {r.sales_order: r.name for r in rows}


def _split_amount(total, ratios):
	"""Split ``total`` across ``ratios`` (a list of floats summing to 1.0),
	rounded to 2dp, with the rounding remainder pushed onto the largest
	share so the parts always add back to ``total`` exactly.

	Exactness matters: Employee Salary.validate_total rejects a row whose
	order-wise gross amounts do not sum to the row's total.
	"""
	total = flt(total, 2)
	if not ratios:
		return []
	parts = [flt(total * r, 2) for r in ratios]
	drift = flt(total - sum(parts), 2)
	if drift:
		biggest = max(range(len(parts)), key=lambda i: abs(ratios[i]))
		parts[biggest] = flt(parts[biggest] + drift, 2)
	return parts


def _build_order_allocations(rows, order_days_map, log_lines=None):
	"""Turn each payroll row into one or more sales-order allocations.

	Payable days include paid leave and holidays, which belong to no single
	order, so the whole payable figure is apportioned in the same ratio as
	the days the employee actually checked in against each order. When
	there is no checkin order data at all, the employee's default sales
	order (Employee.sales_order) takes the full amount.
	"""
	# Resolve cost centers for every order we are about to reference.
	wanted = set()
	for r in rows:
		wanted.update(order_days_map.get(r["employee"], {}).keys())
		if r.get("sales_order"):
			wanted.add(r["sales_order"])
	cc_map = _fetch_cost_centers_for_orders(wanted)

	allocations = []
	for r in rows:
		emp = r["employee"]
		payable_days = flt(r.get("payable_days"))
		due = flt(r.get("total_salary_due"))
		salary_amount = flt(r.get("salary_amount"))

		day_tally = dict(order_days_map.get(emp) or {})
		# Drop non-positive tallies defensively.
		day_tally = {so: d for so, d in day_tally.items() if flt(d) > 0}

		if not day_tally:
			default_so = r.get("sales_order")
			if not default_so:
				if log_lines is not None:
					log_lines.append(
						"{0}: no checkin sales order and no default on Employee "
						"master - salary not allocated to any order.".format(emp)
					)
				continue
			allocations.append({
				"employee": emp,
				"employee_name": r.get("employee_name"),
				"sales_order": default_so,
				"cost_center": cc_map.get(default_so),
				"worked_days": 0.0,
				"allocated_days": flt(payable_days, 2),
				"allocation_ratio": 100.0,
				"salary_amount": flt(salary_amount, 2),
				"total_salary_due": flt(due, 2),
				"slot": 1,
				"source": "Employee Default",
			})
			continue

		ordered = sorted(day_tally.items(), key=lambda kv: (-kv[1], kv[0]))
		folded = False
		if len(ordered) > MAX_ORDER_SLOTS:
			# Keep the busiest orders; the tail's days are folded into them
			# pro-rata below, so no amount is lost.
			dropped = ordered[MAX_ORDER_SLOTS:]
			ordered = ordered[:MAX_ORDER_SLOTS]
			folded = True
			if log_lines is not None:
				log_lines.append(
					"{0}: worked on {1} sales orders, only {2} slots available - "
					"{3} folded pro-rata into the largest.".format(
						emp, len(day_tally), MAX_ORDER_SLOTS,
						", ".join(so for so, _ in dropped),
					)
				)

		total_days = sum(d for _so, d in ordered)
		ratios = [d / total_days for _so, d in ordered]
		due_parts = _split_amount(due, ratios)
		salary_parts = _split_amount(salary_amount, ratios)
		day_parts = _split_amount(payable_days, ratios)

		for i, (so, worked) in enumerate(ordered):
			allocations.append({
				"employee": emp,
				"employee_name": r.get("employee_name"),
				"sales_order": so,
				"cost_center": cc_map.get(so),
				"worked_days": flt(worked, 2),
				"allocated_days": day_parts[i],
				"allocation_ratio": flt(ratios[i] * 100.0, 2),
				"salary_amount": salary_parts[i],
				"total_salary_due": due_parts[i],
				"slot": i + 1,
				"source": "Folded" if folded else "Checkin",
			})

	return allocations


def _calculate_employee(emp, from_date, to_date, days_in_period,
                        att, leaves, holiday_dates,
                        balance, tds, advance,
                        cl_balance=0.0, cl_generated=0.0,
                        payable_balance=0.0, al_eligible=False,
                        payable_days_override=None,
                        payable_days_source=None,
                        lookahead_presentish=None,
                        lookbehind_presentish=None,
                        lwp_dates=None,
                        neighbour_holidays=None,
                        travelling_dates=None,
                        al_rule=False,
                        cl_credited_holidays=None,
                        al_booked_dates=None,
                        holiday_rule=None):
	gross = flt(emp.get("gross_salary"))
	basic = flt(emp.get("basic_salary"))
	staff_type = emp.get("staff_type")
	location = emp.get("location")

	is_worker_site = (staff_type == "Worker" and location == "Site")
	is_worker_field_site = (staff_type in ("Worker", "Field") and location == "Site")
	is_worker_haridwar = (staff_type == "Worker" and location == "Haridwar")
	is_worker_noida_or_hwr = (staff_type == "Worker" and location in ("Noida", "Haridwar"))
	is_driver = (staff_type == "Driver")
	# OT applies to Worker@Noida/Haridwar and to all Drivers (any location).
	ot_eligible = is_worker_noida_or_hwr or is_driver
	# Late tracking is N/A for Worker/Field at Site (per business rule).
	skip_late_metrics = is_worker_field_site

	# AL is gated by BOTH: employee has a row in OTPL Employee Leave Balance
	# AND the employee's Business Line has al_eligible=1 (observation #12).
	al_enabled = bool(is_worker_site and al_eligible)

	# Field staff earn AL by the same qualifying-holiday rule as Worker@Site, but
	# the balance is forfeited the moment they take leave. No OTPL Employee Leave
	# Balance row or AL-eligible Business Line is required — the row is created on
	# submit if missing.
	field_al_enabled = (staff_type == "Field")

	# Outside Site, every other staff type earns AL when the employee's Business
	# Line + Location + Staff Type match a row of that Business Line's AL Rules
	# (utils/al_policy.py). Such an employee earns AL — not work-on-holiday CL —
	# for a worked qualifying holiday, and leave is paid from AL first, then CL.
	rule_al_enabled = bool(al_rule) and location != "Site" and not field_al_enabled
	if is_worker_site and al_enabled:
		al_mode = "Worker@Site"
	elif field_al_enabled:
		al_mode = "Field"
	elif rule_al_enabled:
		al_mode = "Business Line AL Rule"
	else:
		al_mode = ""

	# CL is never used to pay approved leave for Workers (any location) or Field
	# staff. Their CL is an opening balance carried to year end and encashed, so
	# it is reported in Col O but left untouched by Col M. Drivers and Manager /
	# Director / Staff still have CL adjusted against approved leave.
	cl_adjustable = staff_type not in CL_ENCASHMENT_ONLY_STAFF_TYPES

	# Attendance aggregates -----------------------------------------------------
	present_dates = att.get("present_dates", set())
	half_day_dates = att.get("half_day_dates", set())
	absent_dates = att.get("absent_dates", set())
	absent_no_punch_dates = att.get("absent_no_punch_dates", set())
	processed_dates = att.get("processed_dates", set())
	late_count = 0 if skip_late_metrics else att.get("late_count", 0)
	late_entry_count = 0 if skip_late_metrics else att.get("late_entry_count", 0)
	early_exit_count = 0 if skip_late_metrics else att.get("early_exit_count", 0)
	# Total late/early marks — drives the ESS Location count rule (3/5/5).
	late_early_total = late_entry_count + early_exit_count
	extra_late_entry_count = 0 if skip_late_metrics else att.get("extra_late_entry_count", 0)
	extra_early_exit_count = 0 if skip_late_metrics else att.get("extra_early_exit_count", 0)
	# Extra-late half-days to deduct = (extra late entries + extra early exits) / 2.
	extra_late_half_days = (extra_late_entry_count + extra_early_exit_count) / 2.0
	working_hours = flt(att.get("working_hours", 0.0))
	false_attendance_count = att.get("false_attendance_count", 0)

	# Approved leaves (per observation #7 separated) ----------------------------
	full_leave_dates = leaves.get("full_leave_dates", set())
	half_leave_dates = leaves.get("half_leave_dates", set())

	# A full-day approved leave is added back through adj_cl / adj_al, so it must
	# NOT also be counted as a worked day. Normally it cannot be — a full-day leave
	# produces "On Leave" attendance, which is in neither set — so this is a no-op.
	# It matters for a date the employee was fully away on two half-day leaves but
	# whose Attendance still reads "Half Day" (pairs approved before they began
	# merging into one full-day leave). Without this the day would be counted twice:
	# once in days_worked and again in adj_cl.
	present_dates = present_dates - full_leave_dates
	half_day_dates = half_day_dates - full_leave_dates
	short_leave_count = leaves.get("short_leave_count", 0)
	approved_leaves_count = len(full_leave_dates)  # full-day only

	# Holiday rule (utils/holiday_rule.py): every holiday is paid by
	# decide_holiday_by_neighbours. Inside leave it is not a leave day (rule 3)
	# — except for people with AL, whose AL keeps paying the leave with its
	# holidays counted in (rule 4). ``holiday_rule`` is the context from
	# _fetch_holiday_rule_context; without it Col H keeps the old window rule.
	hr_ctx = holiday_rule or {}
	has_al = bool(al_enabled or field_al_enabled or rule_al_enabled)
	# Only holidays from RULE_START on; earlier ones keep the old window rule.
	rule_holidays = _rule_holidays(holiday_dates) if hr_ctx else set()
	# The full-day leave days CL / AL pay (Col M / N).
	leave_days = full_leave_dates if has_al else (full_leave_dates - rule_holidays)

	# "Present-ish" set for holiday qualification per observation #5
	# (half day counts as present, both from attendance and approved half leave).
	# Dates from the first few days of the NEXT month are folded in via
	# ``lookahead_presentish`` so that a holiday at (or near) the end of the
	# period can still qualify off attendance that lands in the next month, and
	# the last few days of the PREVIOUS month via ``lookbehind_presentish`` so a
	# holiday at (or near) the start of the period can qualify off attendance
	# that lands in the previous month.
	presentish_dates = (
		present_dates
		| half_day_dates
		| half_leave_dates
		| (lookahead_presentish or set())
		| (lookbehind_presentish or set())
	)

	# ---- Qualified holidays --------------------------------------------------
	# A holiday qualifies when the employee was present on AT LEAST ONE of the 3
	# WORKING days BEFORE it AND on AT LEAST ONE of the 3 WORKING days AFTER it.
	# One present day on each side is enough — not every day.
	#
	# The window is counted in WORKING days, not calendar days, and OTHER
	# HOLIDAYS are the ONLY thing stepped over: walking outwards from the
	# holiday, a date that is itself a holiday does not consume one of the three
	# slots, so the walk always lands on three days the employee was rostered to
	# work.
	#
	# e.g. Sat 15th is a holiday and so is Sun 16th: the three working days after
	# the 15th are Mon 17th, Tue 18th and Wed 19th.
	#
	# EVERY other day spends a slot, leave included. A day of approved leave is a
	# working day the employee did not work — it is not presence, and it is not
	# skipped either. So if all three working days on one side are leave days,
	# the holiday does NOT qualify; one present day among them is enough.
	#
	# Skipping holidays also makes the old "bunch consecutive holidays into one
	# block" step unnecessary: every holiday in a run steps over the rest of the
	# run and lands on exactly the same three working days either side, so a run
	# still qualifies (or fails) as one.
	#
	# "Present" here is present-ish: Present or Half Day attendance, or an
	# approved half-day leave (the other half was worked). An Absent, a full-day
	# leave, or a day with no attendance record all spend a slot without being
	# presence — none of them actively disqualifies, they just fail to support.
	#
	# Dates either side that fall outside the payroll period come from
	# lookbehind_presentish / lookahead_presentish, and the holidays to skip out
	# there from neighbour_holidays, so a holiday at the edge of the month is
	# judged on real data.
	#
	# This one rule drives BOTH Col H (Days Worked) and Col G (AL Generated).
	holidays_to_skip = holiday_dates | (neighbour_holidays or set())

	# A holiday can only be judged once the employee's attendance has actually
	# been processed that far, so the count stops at their last processed day.
	# Without this every remaining holiday of the month would qualify by default
	# in a mid-period run: the days around it have no attendance record yet, and
	# unknown days are ignored by the window check above. Taken per employee
	# rather than company-wide, so one employee's stray future-dated attendance
	# cannot pull everyone else's cutoff forward.
	holiday_cutoff = max(processed_dates) if processed_dates else None

	qualified_holidays = 0
	qualifying_holiday_dates = set()   # used to net Col L
	for h in holiday_dates:
		if holiday_cutoff is None or h > holiday_cutoff:
			continue
		# If the employee was on approved (full-day) leave on the holiday itself,
		# the holiday is neither "earned" nor worked: it must NOT generate AL
		# (Col G) and must NOT count as a worked holiday (Col H). It is already
		# accounted for via the leave adjustment (adj_cl / adj_al), so counting
		# it here too would both over-state AL Generated and double-count the day
		# in payable_days.
		if h in full_leave_dates:
			continue
		if holiday_window_qualifies(h, presentish_dates, holidays_to_skip):
			qualified_holidays += 1
			qualifying_holiday_dates.add(h)

	# ---- Col G: AL Generated --------------------------------------------------
	# One AL per qualifying holiday the employee was NOT marked Leave or Absent
	# on (they need not have worked it). Full-day leave on the holiday is already
	# kept out of qualifying_holiday_dates above; Absent is taken out here. Only
	# for Worker@Site on an AL-eligible business line, and for Field staff.
	al_holiday_dates = qualifying_holiday_dates - absent_dates
	# Forced Leave earns no AL. Its days are Present only so that salary is paid;
	# they are not work, so a holiday qualifies for AL only on real presence —
	# judged again without the forced-leave days (Col H still counts it).
	forced_dates = att.get("forced_leave_dates", set())
	if forced_dates:
		al_presentish = presentish_dates - forced_dates
		al_qualifying = {h for h in qualifying_holiday_dates
		                 if holiday_window_qualifies(h, al_presentish, holidays_to_skip)}
	else:
		al_qualifying = qualifying_holiday_dates
	al_holiday_dates &= al_qualifying
	al_generated = len(al_holiday_dates) if (al_enabled or field_al_enabled) else 0
	al_half_dates = set()
	if rule_al_enabled:
		# Business Line AL Rule: AL replaces the work-on-holiday CL credit, on the
		# same terms — a qualifying holiday actually WORKED earns 1 (Present) or
		# 0.5 (Half Day). A holiday that already earned CL (credited before the
		# rule was set) does not earn AL as well.
		credited = cl_credited_holidays or set()
		al_holiday_dates = ((present_dates - forced_dates) & al_qualifying) - credited
		al_half_dates = (half_day_dates & al_qualifying) - credited - al_holiday_dates
		al_generated = len(al_holiday_dates) + 0.5 * len(al_half_dates)
	if not al_mode:
		al_holiday_dates = set()
	al_generated_on = ", ".join(
		[d.strftime("%d-%b-%Y") for d in sorted(al_holiday_dates)]
		+ [d.strftime("%d-%b-%Y") + " (½)" for d in sorted(al_half_dates)]
	) if al_generated else ""

	# ---- Col H: Days Worked (Worked / Holidays / Leave Adjustment) -----------
	# Half days count as a full present day here (obs #5); the 0.5-day salary
	# impact is taken out separately via the Late Deduction column (Col K), so
	# counting half days as 1 here prevents a 1.5-day net loss for the employee.
	effective_present_dates = present_dates

	non_holiday_present = sum(
		1 for d in (effective_present_dates | half_day_dates | half_leave_dates)
		if d not in holiday_dates
	)

	# Driver rule: a holiday the driver actually WORKED gives a flat ₹700 OT
	# (Col S) ON TOP of the day's pay — the day itself stays in Col H.
	#
	# Gated on being PRESENT, not on the holiday qualifying. The qualifying
	# (sandwich) rule decides whether an UNWORKED holiday is earned; a day the
	# driver actually drove is earned by the work itself.
	driver_worked_qh = (present_dates & holiday_dates) if is_driver else set()

	# Non-Driver Work-on-Holiday: a holiday the employee is Present (1) or Half Day
	# (0.5) on. Reported for information (for Manager / Director / Staff a worked
	# QUALIFYING holiday also earns CL via the work-on-holiday job), but it is NOT
	# deducted from Days Worked.
	#
	# A monthly-salaried employee's holidays already sit inside the month's pay, so
	# deducting a worked holiday removed pay they would have received by staying at
	# home — working the day left them worse off by one day's salary per holiday
	# worked. The CL credit is a comp-off ON TOP of normal pay, not a substitute
	# for it.
	worked_holiday_full = (present_dates & holiday_dates) if not is_driver else set()
	worked_holiday_half = (half_day_dates & holiday_dates) if not is_driver else set()
	work_on_holiday = len(worked_holiday_full) + 0.5 * len(worked_holiday_half)

	# A worked holiday is NOT netted out of Days Worked for Drivers either. A
	# qualifying holiday is already earned pay that sits inside the month; taking
	# it back out because the driver punched in left them a day's salary worse off
	# for having driven on their day off. The flat ₹700 (Col S) is compensation ON
	# TOP of that day, not a substitute for it — the same reasoning as the
	# non-Driver work-on-holiday CL credit above.
	# days_worked itself is summed after Col M / N: under the holiday rule a
	# holiday next to leave is paid if AL / CL paid that leave day.

	# ---- Col K: Late deduction days -----------------------------------------
	# K = approved-half-day-leaves / 2   (half-day LEAVE part; the only Half Day now)
	#   + late-mark deduction            (ESS Location count rule applied to the
	#                                      total late_entry + early_exit marks)
	#   + extra-late half-days           ((extra_late + extra_early) / 2, direct)
	approved_half_days = len(half_leave_dates)

	# Late-mark deduction from the ESS Location "Leave Deduction Rules" (defaults
	# 3 / 5 / 5) applied to the total late/early marks:
	#   total >= late_count_for_full_day  -> 1 day, plus 0.5 for each mark beyond
	#                                        treat_late_as_half_day_after
	#   total >= late_count_for_half_day  -> 0.5 day
	#   else                              -> 0
	late_count_for_half_day = cint(emp.get("late_count_for_half_day")) or 3
	late_count_for_full_day = cint(emp.get("late_count_for_full_day")) or 5
	treat_late_as_half_day_after = cint(emp.get("treat_late_as_half_day_after")) or 5
	late_mark_deduction = 0.0
	if late_early_total >= late_count_for_full_day:
		late_mark_deduction = 1.0
		if late_early_total > treat_late_as_half_day_after:
			late_mark_deduction += (late_early_total - treat_late_as_half_day_after) * 0.5
	elif late_early_total >= late_count_for_half_day:
		late_mark_deduction = 0.5

	late_deduction = approved_half_days / 2.0 + late_mark_deduction + extra_late_half_days

	# ---- Col L: Absent w/o info (observation #4) -----------------------------
	# Count of Attendance.status='Absent' (excluding false attendance) with NO
	# check-in and NO check-out at all, MINUS any qualifying holiday (OR rule,
	# Col H) that falls on such a day. A qualifying holiday is a paid/earned
	# holiday (counted in Days Worked); if a holiday date was also marked Absent,
	# that Absent must not be double-counted against the employee here.
	#
	# An Absent caused by a missing punch (checked in but forgot to check out, or
	# the reverse) is NOT absent without info.
	#
	# Col L is for information only: it is not deducted from Payable Days. Every
	# absent day is already unpaid because it is not in Days Worked (one day per
	# absence).
	# (computed after Col M / N, against the holidays Col H pays)

	# ---- Col M / N: Adjusted from CL / AL ------------------------------------
	# CL comes from the standard "Casual Leave" allocation (passed in by the
	# caller). AL comes from OTPL Employee Leave Balance.
	#
	# AL Bal is only available when AL is enabled (Worker@Site + opening row +
	# AL-eligible business line); otherwise it's treated as 0 for the M
	# formula.
	#
	# N = If(AL Bal >= approved, approved, AL Bal)
	# M = If(approved > AL Bal,
	#        If((approved - AL Bal) >= 2,
	#           If(CL Bal >= 2, 2, CL Bal),
	#           If(CL Bal > 0, approved - AL Bal, 0)),
	#        0)
	#
	# NOTE: Absent days (Col L) are NOT subtracted here. Approved leaves and
	# Absent attendance are independent (approved leave -> "On Leave"; absent ->
	# "Absent"); netting the two counts would wrongly forfeit a paid leave day
	# the employee has CL/AL balance for whenever they also have absences in the
	# same month. (Col L is not deducted in payable_days either: the absent day
	# is simply not in Days Worked, so it costs one day.)
	cl_balance = flt(cl_balance)
	cl_generated = flt(cl_generated)

	al_balance = _stored_al_balance(balance)

	# CL available to absorb THIS period's leave = the opening balance plus any
	# work-on-holiday CL earned during the period. The opening balance alone is
	# taken as on from_date, so CL earned mid-month (its ledger entry is dated on
	# the holiday) would otherwise sit unusable until the next payroll.
	cl_available = cl_balance + cl_generated

	# Field staff draw on opening AL PLUS the AL earned this period — a comp-off
	# earned by working a Sunday must be usable for leave taken in the same month.
	if al_enabled:
		effective_al = al_balance
	elif field_al_enabled or rule_al_enabled:
		effective_al = al_balance + al_generated
	else:
		effective_al = 0
	# Leave Without Pay is never adjusted from CL — it was decided as unpaid.
	adjusted_leaves = len(leave_days - (lwp_dates or set()))

	# AL pays ANY approved full-day leave — Leave Without Pay included. An
	# AL-earning employee (Worker@Site, Field) never draws CL, so OTPL Leave books
	# every one of their leave days as LWP; AL is the only thing that can pay them.
	al_adjustable_leaves = len(leave_days) if (al_enabled or field_al_enabled) else adjusted_leaves

	# Col N: Adjusted from AL
	if rule_al_enabled:
		# AL first, then CL. OTPL Leave already applied that order when it booked
		# the leave: the days AL could cover stay on the OTPL Leave only
		# (al_dates, no Leave Application), and only the rest drew Casual Leave
		# (still capped at 2 a month), then LWP. So CL pays exactly the days
		# booked as CL — that keeps the CL ledger and Col M in step — and AL pays
		# every other full-day leave it can: its own booked days, plus LWP days,
		# since AL earned during this period was not known at booking time.
		cl_booked = (len(leave_days - (lwp_dates or set()) - (al_booked_dates or set()))
		             if cl_adjustable else 0)
		adj_cl = min(cl_booked, max(cl_available, 0))
		adj_al = min(max(effective_al, 0), max(len(leave_days) - adj_cl, 0))
		closing_al = effective_al - adj_al
	elif al_enabled or field_al_enabled:
		adj_al = (al_adjustable_leaves if effective_al >= al_adjustable_leaves
		          else effective_al)
		if field_al_enabled:
			# Use-it-or-lose-it: taking ANY approved leave in the period — Leave
			# Without Pay included — wipes the whole Field AL balance, not just the
			# days consumed.
			applied_for_leave = bool(full_leave_dates or half_leave_dates)
			closing_al = 0.0 if applied_for_leave else (effective_al - adj_al)
		else:
			closing_al = al_balance + al_generated - adj_al
	else:
		adj_al = 0
		closing_al = 0

	# Col M: Adjusted from CL — whatever AL did not already cover.
	al_used_against_leave = adj_al if (al_enabled or field_al_enabled) else effective_al
	if rule_al_enabled:
		pass   # adj_cl already set alongside adj_al above
	elif not cl_adjustable:
		# CL is kept for year-end encashment, never spent on leave.
		adj_cl = 0
	elif adjusted_leaves > al_used_against_leave:
		uncovered = adjusted_leaves - al_used_against_leave
		if uncovered >= 2:
			adj_cl = 2 if cl_available >= 2 else max(cl_available, 0)
		else:
			adj_cl = uncovered if cl_available > 0 else 0
	else:
		adj_cl = 0

	# ---- Col H (cont.): holidays under the holiday rule ----------------------
	# Judged on the last working day before and the first working day after. The
	# old 3-working-day result above now only feeds AL earned (Col G).
	paid_holiday_dates = {h for h in qualifying_holiday_dates if h not in rule_holidays}
	holidays_not_decided = []
	if rule_holidays:
		# Leave days actually paid, given in DATE ORDER: CL pays its booked days,
		# AL the rest it covers. A day so paid counts as paid leave in the test.
		leave_paid = set()
		if has_al:
			if rule_al_enabled:
				cl_set = leave_days - (lwp_dates or set()) - (al_booked_dates or set())
				leave_paid |= set(sorted(cl_set)[:int(flt(adj_cl))])
				leave_paid |= set(sorted(leave_days - cl_set)[:int(flt(adj_al))])
			else:
				leave_paid |= set(sorted(leave_days)[:int(flt(adj_al))])
		good_dates = presentish_dates | set(hr_ctx.get("paid_leave_dates") or ()) | leave_paid
		decided_dates = (good_dates | full_leave_dates | (lwp_dates or set())
		                 | set(hr_ctx.get("lwp_dates") or ()))
		last_processed = max(filter(None, [hr_ctx.get("last_processed"), holiday_cutoff]), default=None)

		def _is_known(d):
			# Days before the period were settled by earlier payrolls.
			return (d < from_date or d in decided_dates
			        or (last_processed is not None and d <= last_processed))

		doj = hr_ctx.get("date_of_joining")
		last_working_day = hr_ctx.get("last_working_day")
		for h in sorted(rule_holidays):
			if doj and h < doj:
				continue
			if last_working_day and h > last_working_day:
				continue
			if h in leave_days and (h in leave_paid or not has_al):
				# AL already paid it as a leave day (rule 4). (Non-AL people
				# never have a rule holiday among their leave days.)
				continue
			verdict = decide_holiday_by_neighbours(h, good_dates, _is_known, holidays_to_skip)
			if verdict == "paid":
				paid_holiday_dates.add(h)
			elif verdict == "undecided":
				holidays_not_decided.append(h)
	qualified_holidays = len(paid_holiday_dates)

	days_worked = non_holiday_present + qualified_holidays
	# Each false attendance still deducts 2 days from days worked.
	days_worked -= 2 * false_attendance_count
	days_worked = max(days_worked, 0)

	# Col L (see above): Absent-without-info days less the holidays Col H pays.
	absent_on_qualifying_holiday = len(absent_no_punch_dates & paid_holiday_dates)
	absent_count = len(absent_no_punch_dates) - absent_on_qualifying_holiday

	# ---- Col O / P: Balances --------------------------------------------------
	# CL earned by working a holiday during THIS period is added back here, the
	# same way Col P adds al_generated. Without it the credit only surfaces from
	# the next period, since the opening balance is taken as on from_date and the
	# credit ledger entry is dated on the holiday.
	balance_cl = cl_available - adj_cl

	# ---- Col Q: Payable Days -------------------------------------------------
	# Per observation #23 do NOT clamp negative values.
	#
	# Col L (absent without information) is NOT subtracted (client decision,
	# 2026-11-16): an absent day is already missing from Days Worked (Col H),
	# so it costs one day's pay. Subtracting L as well charged two days per
	# absence and drove 30 employees' payable days negative in October 2026.
	# Col L stays on the sheet for information.
	payable_days = days_worked - late_deduction + adj_cl + adj_al

	# Dummy-employee override: when this employee is set as another
	# Employee's ``dummy_employee``, Col Q is taken from the parent.
	# Everything downstream of Q (R, S, T, U, V, W) is then computed using
	# the overridden value with the dummy's own basic/gross.
	if payable_days_override is not None:
		payable_days = flt(payable_days_override)

	# ---- Col R: Salary Amount -------------------------------------------------
	days_in_month = monthrange(from_date.year, from_date.month)[1]
	per_day = (gross / days_in_month) if days_in_month else 0
	salary_amount = per_day * payable_days

	# Hours of approved half-day / short leave on days counted in H (non-holiday
	# working days). A date with both keeps only the half day.
	ot_half_leave_days = len(half_leave_dates - holiday_dates)
	ot_short_leave_days = len(leaves.get("short_leave_dates", set())
	                          - half_leave_dates - full_leave_dates - holiday_dates)
	ot_leave_hours = (ot_half_leave_days * HALF_DAY_LEAVE_HOURS
	                  + ot_short_leave_days * SHORT_LEAVE_HOURS)

	# ---- Col S: OT/HRA/Petrol (observations #17, #18) ------------------------
	# OT hours = [working_hours + (QUALIFYING holidays * 8)] - (days_worked * 8)
	# OT amount = OT hours * (gross / (days_in_month * 8))
	# Only QUALIFYING holidays (OR rule, the same ones counted in Col H Days
	# Worked) contribute their 8 hours — not every holiday-list date. A holiday
	# the employee did not earn (no present-ish neighbour) is not part of days
	# worked, so it must not inflate OT hours either.
	ot_hra_petrol = 0.0
	ot_hours = 0.0
	driver_out_of_station_days = 0
	if is_driver:
		# Driver OT (hardcoded rupee rule) — REPLACES the hours-based OT:
		#   * Worked holiday  -> flat ₹700 (local or out of station)
		#   * Working day     -> checkout band (local or out of station),
		#                        plus ₹200 if the day was spent out of station
		checkout_by_date = att.get("checkout_by_date", {})
		travel_dates = travelling_dates or set()
		driver_ot = 0.0
		for d in driver_worked_qh:
			driver_ot += DRIVER_HOLIDAY_OT
		for d in present_dates:
			if d in holiday_dates:
				continue   # worked holiday handled above
			driver_ot += _driver_checkout_ot(checkout_by_date.get(d), d)
			# Out of station: a flat allowance on top of whatever the punch-out
			# earned. Holidays are excluded — they took the flat holiday rate
			# above, which already covers local and out-of-station alike.
			if d in travel_dates:
				driver_ot += DRIVER_OUT_OF_STATION_OT
				driver_out_of_station_days += 1
		ot_hra_petrol = driver_ot
	elif ot_eligible and gross and days_in_month:
		# An approved half day / short leave day counts as a whole day in H, but
		# the worker is only expected for part of it. The leave is already charged
		# by its own rule (Col K for a half day), so the hours it covers are not
		# expected for OT either — otherwise the same leave is deducted twice.
		ot_hours = (
			working_hours
			+ (qualified_holidays * STD_HOURS_PER_DAY)
			+ ot_leave_hours
			- (days_worked * SALARY_HOURS_PER_DAY)
		)
		hourly_rate = gross / (days_in_month * SALARY_HOURS_PER_DAY)
		ot_hra_petrol = ot_hours * hourly_rate

	# ---- Col T: Incentive (observation #11) ----------------------------------
	# If Days Worked (Col H) >= days_in_month => Rs 200; Worker@HWR only.
	incentive = 0.0
	if is_worker_haridwar and days_worked >= days_in_month:
		incentive = WORKER_HARIDWAR_INCENTIVE

	# ---- Col U: Total Salary Due ---------------------------------------------
	total_salary_due = salary_amount + ot_hra_petrol + incentive

	# ---- Col V: PF Employee --------------------------------------------------
	# PF basic wage band:
	#   * basic < min_wages              -> use min_wages
	#   * min_wages <= basic <= max_wage_pf -> use basic
	#   * basic > max_wage_pf            -> use max_wage_pf
	# When Employee.no_validation = 1, override with no_validation_base_salary
	# (band check bypassed entirely).
	# Computed only if UAN is populated.
	no_validation = cint(emp.get("no_validation"))
	min_wages = flt(emp.get("min_wages"))
	max_wage_pf = flt(emp.get("max_wage_pf"))
	max_wage_esic = flt(emp.get("max_wage_esic"))

	if no_validation:
		pf_basic = flt(emp.get("no_validation_base_salary"))
	else:
		pf_basic = basic
		if min_wages and pf_basic < min_wages:
			pf_basic = min_wages
		if max_wage_pf and pf_basic > max_wage_pf:
			pf_basic = max_wage_pf

	pf_employee = 0.0
	if emp.get("uan_no") and pf_basic and days_in_month:
		pf_employee = (pf_basic / days_in_month) * payable_days * PF_EMPLOYEE_RATE

	# ---- Col W: ESIC Employee ------------------------------------------------
	# ESIC basic wage band (computed only if ESIC No is populated):
	#   * basic < min_wages                   -> use min_wages
	#   * min_wages <= basic <= max_wage_esic -> use basic
	#   * basic > max_wage_esic               -> use max_wage_esic (capped)
	esic_employee = 0.0
	if emp.get("esic_no") and days_in_month:
		esic_base = basic
		if min_wages and esic_base < min_wages:
			esic_base = min_wages
		if max_wage_esic and esic_base > max_wage_esic:
			esic_base = max_wage_esic
		if esic_base:
			esic_employee = (esic_base / days_in_month) * payable_days * ESIC_EMPLOYEE_RATE

	# ---- Col Y / Z: Employer shares -------------------------------------------
	pf_employer = pf_employee * PF_EMPLOYER_FACTOR
	esic_employer = esic_employee * ESIC_EMPLOYER_FACTOR

	# ---- TDS -----------------------------------------------------------------
	tds_amount = flt(tds)

	# If salary amount (R) is negative, zero out V/W/X/Y/Z (no statutory
	# deductions / TDS on a negative wage).
	if salary_amount < 0:
		pf_employee = 0.0
		esic_employee = 0.0
		tds_amount = 0.0
		pf_employer = 0.0
		esic_employer = 0.0

	# ---- Col AA / AB ---------------------------------------------------------
	full_adv = flt(advance.get("full", 0.0))
	part_adv = flt(advance.get("part", 0.0))

	# ---- Col AC: Net Amount Payable ------------------------------------------
	net_payable = (
		total_salary_due - pf_employee - esic_employee - tds_amount - full_adv - part_adv
	)

	# ---- Col AD: Expenses balance (observation #16) --------------------------
	# Payroll Payable ledger balance as of period end (debit - credit, so
	# negative = the company owes the employee), with the part advance taken
	# back out: the part-advance voucher already debits this same payable, and
	# AC deducts AB on its own, so leaving it in AD would deduct it twice.
	#   AD = balance - AB, whatever the sign of the balance.
	# The old rule added AB back when the balance was negative, which read the
	# raw debit-minus-credit figure as if it were a positive liability and
	# took the part advance off twice for anyone owed money (Oct 2026:
	# TRIYOGI understated by 2 x 5,000; the payment request was right).
	pp_balance = flt(payable_balance)
	expenses_balance = pp_balance - part_adv

	# ---- Col AE: Extra Allowance (observations #19, #20) ---------------------
	# TADA  -> only Worker/Site or Field/Site, daily_tada × days marked Present
	#          (worked holidays included, false attendance and leave days
	#          excluded). A site check-in is always a full day, so there is no
	#          half-day rule here.
	# HRA/Conveyance/Telephone -> everyone EXCEPT Worker/Site & Field/Site.
	#          HRA and Conveyance are monthly figures prorated on Col Q
	#          (payable days / days in month), so zero payable days pays no
	#          HRA or Conveyance. Q is not clamped upstream, so the ratio is
	#          bounded to 0..1 here - never negative, never above the monthly
	#          figure. Telephone stays flat.
	tada_amount = 0.0
	tada_days = 0.0
	if is_worker_field_site:
		# Forced Leave days are paid as salary only: no TA/DA for a day the
		# employee was sent home.
		tada_days = len(present_dates - att.get("forced_leave_dates", set()))
		tada_amount = flt(emp.get("daily_tada")) * tada_days
	hra = conv = tel = 0.0
	if not is_worker_field_site:
		allowance_ratio = (
			min(max(flt(payable_days) / days_in_month, 0.0), 1.0) if days_in_month else 0.0
		)
		hra = flt(emp.get("hra_amount")) * allowance_ratio
		conv = flt(emp.get("conveyance_amount")) * allowance_ratio
		tel = flt(emp.get("telephone_amount"))
	extra_allowance = tada_amount + hra + conv + tel

	# ---- Col AF: Net amount to pay (observation #21) -------------------------
	# AF = AC - AD + AE
	net_to_pay = net_payable - expenses_balance + extra_allowance

	row = {
		"employee": emp["employee"],
		"employee_name": emp.get("employee_name"),
		"sales_order": emp.get("sales_order"),
		"business_line": emp.get("business_line"),
		"uan_no": emp.get("uan_no"),
		"esic_no": emp.get("esic_no"),
		"gross_salary": gross,
		"basic_salary": basic,
		"al_generated": al_generated,
		"days_worked": flt(days_worked, 2),
		# Col H component breakdown (surfaced in the calculation trace UI)
		"non_holiday_present": non_holiday_present,
		"qualified_holidays": qualified_holidays,
		"paid_holiday_dates": ", ".join(d.strftime("%d-%b-%Y") for d in sorted(paid_holiday_dates)),
		"holidays_not_decided": ", ".join(d.strftime("%d-%b-%Y") for d in holidays_not_decided),
		"holiday_rule": 1 if hr_ctx else 0,
		"work_on_holiday": flt(work_on_holiday, 2),
		# Driver out-of-station working days (surfaced in the calculation trace UI)
		"driver_out_of_station_days": driver_out_of_station_days,
		"false_attendance_count": false_attendance_count,
		"late_count": late_count,
		"late_entry_count": late_entry_count,
		"early_exit_count": early_exit_count,
		"late_early_total": late_early_total,
		"late_mark_deduction": flt(late_mark_deduction, 2),
		"approved_half_days": approved_half_days,
		"extra_late_entry_count": extra_late_entry_count,
		"extra_early_exit_count": extra_early_exit_count,
		"extra_late_half_days": flt(extra_late_half_days, 2),
		"short_leaves_count": short_leave_count,
		"late_deduction_days": flt(late_deduction, 2),
		"absent_no_info_days": absent_count,
		"absent_on_qualifying_holiday": absent_on_qualifying_holiday,
		"adjusted_from_cl": flt(adj_cl, 2),
		"adjusted_from_al": flt(adj_al, 2),
		"balance_cl": flt(balance_cl, 2),
		# Work-on-holiday CL earned within the period (surfaced in the trace UI)
		"cl_generated": flt(cl_generated, 2),
		# Kept so cancelling the payroll can put the balance back exactly.
		"opening_al": flt(al_balance, 2),
		"closing_al": flt(closing_al, 2),
		"al_mode": al_mode,
		"al_generated_on": al_generated_on,
		"payable_days": flt(payable_days, 2),
		"salary_amount": flt(salary_amount, 2),
		"working_hours": flt(working_hours, 2),
		"ot_hra_petrol": flt(ot_hra_petrol, 2),
		"ot_hours": flt(ot_hours, 2),
		"ot_leave_hours": flt(ot_leave_hours, 2),
		"incentive": flt(incentive, 2),
		"tada_amount": flt(tada_amount, 2),
		"hra_amount": flt(hra, 2),
		"conveyance_amount": flt(conv, 2),
		"telephone_amount": flt(tel, 2),
		"extra_allowance": flt(extra_allowance, 2),
		"total_salary_due": flt(total_salary_due, 2),
		"pf_employee_share": flt(pf_employee, 2),
		"esic_employee_share": flt(esic_employee, 2),
		"tds": flt(tds_amount, 2),
		"pf_employer_share": flt(pf_employer, 2),
		"esic_employer_share": flt(esic_employer, 2),
		"full_advance_adjustment": flt(full_adv, 2),
		"part_advance_adjustment": flt(part_adv, 2),
		"net_amount_payable": flt(net_payable, 2),
		"expenses_balance": flt(expenses_balance, 2),
		"net_amount_to_pay": flt(net_to_pay, 2),
		"staff_type": staff_type,
		"location": location,
		"department": emp.get("department"),
	}
	return row


# -----------------------------------------------------------------------------
# Helpers (called from validate)
# -----------------------------------------------------------------------------
def _recompute_row_nets(row):
	# If Salary Amount (R) is negative, zero out V/W/X/Y/Z so they match the
	# Calculate Salary output even after manual edits.
	if flt(row.salary_amount) < 0:
		row.pf_employee_share = 0
		row.esic_employee_share = 0
		row.tds = 0
		row.pf_employer_share = 0
		row.esic_employer_share = 0

	row.net_amount_payable = flt(
		flt(row.total_salary_due)
		- flt(row.pf_employee_share)
		- flt(row.esic_employee_share)
		- flt(row.tds)
		- flt(row.full_advance_adjustment)
		- flt(row.part_advance_adjustment),
		2,
	)
	# Col AF = AC - AD + AE (observation #21)
	row.net_amount_to_pay = flt(
		flt(row.net_amount_payable)
		- flt(row.expenses_balance)
		+ flt(getattr(row, "extra_allowance", 0) or 0),
		2,
	)


def _set_totals(doc):
	t = defaultdict(float)
	for r in doc.employees:
		t["gross"] += flt(r.gross_salary)
		t["payable_days"] += flt(r.payable_days)
		t["salary_amount"] += flt(r.salary_amount)
		t["ot"] += flt(r.ot_hra_petrol)
		t["incentive"] += flt(r.incentive)
		t["due"] += flt(r.total_salary_due)
		t["pfe"] += flt(r.pf_employee_share)
		t["esice"] += flt(r.esic_employee_share)
		t["tds"] += flt(r.tds)
		t["pfemp"] += flt(r.pf_employer_share)
		t["esicemp"] += flt(r.esic_employer_share)
		t["extra"] += flt(getattr(r, "extra_allowance", 0) or 0)

	doc.total_gross_salary = t["gross"]
	doc.total_payable_days = t["payable_days"]
	doc.total_salary_amount = t["salary_amount"]
	doc.total_ot_hra_petrol = t["ot"]
	doc.total_incentive = t["incentive"]
	doc.total_salary_due = t["due"]
	doc.total_pf_employee = t["pfe"]
	doc.total_esic_employee = t["esice"]
	doc.total_tds = t["tds"]
	doc.total_pf_employer = t["pfemp"]
	doc.total_esic_employer = t["esicemp"]
	doc.total_extra_allowance = t["extra"]
	doc.input_for_salary_payable = flt(t["due"] + t["extra"], 2)


def _persist_leave_balances(doc):
	"""Roll the row's closing AL into OTPL Employee Leave Balance, and write
	the movements to the AL ledger (OTPL AL Ledger Entry).

	Only AL-eligible employees (i.e. those that already have an entry in
	OTPL Employee Leave Balance) get updated; CL is tracked by Frappe's
	standard Leave Allocation system and is not written here.
	"""
	for r in doc.employees:
		if not _row_has_al(r):
			# No AL for this employee in this payroll: Closing AL is just 0,
			# not a balance, so leave their stored AL exactly as it is.
			continue
		bal_name = frappe.db.get_value(
			"OTPL Employee Leave Balance", {"employee": r.employee}, "name"
		)
		if not bal_name:
			# Field staff and Business Line AL Rule employees earn AL without being
			# seeded in this table, so create the row on first submit — otherwise
			# their closing AL could never become next period's opening.
			if r.staff_type != "Field" and r.get("al_mode") != "Business Line AL Rule":
				continue
			bal = frappe.get_doc({
				"doctype": "OTPL Employee Leave Balance",
				"employee": r.employee,
				"employee_name": r.employee_name,
				"al_balance": 0,
			})
			bal.flags.ignore_permissions = True
			bal.insert(ignore_permissions=True)
			bal_name = bal.name
		al_policy.post_payroll_movements(
			doc, r,
			opening=_opening_al(r),
			generated=r.al_generated,
			consumed=r.adjusted_from_al,
			closing=r.closing_al,
			generated_on=r.get("al_generated_on"),
			al_mode=r.get("al_mode"),
		)
		frappe.db.set_value(
			"OTPL Employee Leave Balance",
			bal_name,
			{
				"al_balance": flt(r.closing_al),
				"as_on_date": doc.to_date,
			},
			update_modified=True,
		)


def _stored_al_balance(balance):
	"""Opening AL from an OTPL Employee Leave Balance record (as a dict).

	A stored balance of 0 is a real balance. The year's opening is used only
	when there is no balance at all (no record)."""
	al = balance.get("al_balance")
	if al is None:
		al = balance.get("year_opening_al")
	return flt(al)


def _row_has_al(row):
	"""Whether AL applies to this payroll row, i.e. its Closing AL is a real
	balance to carry forward.

	Rows calculated since AL Rule (al_mode) was added say so directly: blank
	means no AL. Older rows (al_mode never set) had no-AL rows forced to
	Closing AL 0 with nothing generated or used; Field staff are excluded from
	that test because their balance is forfeited to 0 by any leave."""
	mode = row.get("al_mode")
	if mode is not None:
		return bool(mode)
	if row.get("staff_type") == "Field":
		return True
	return bool(flt(row.get("closing_al")) or flt(row.get("adjusted_from_al"))
	            or flt(row.get("al_generated")))


def _opening_al(row):
	"""The AL balance a payroll row was calculated from.

	Rows calculated before Opening AL was stored fall back to P + N - G, which
	is exact except for Field staff who took leave (their unused rest was
	forfeited, so only the part they used can be recovered).
	"""
	return flt(row.get("opening_al")) or max(
		flt(row.get("closing_al")) + flt(row.get("adjusted_from_al")) - flt(row.get("al_generated")), 0)


def _restore_leave_balances(doc):
	"""Undo _persist_leave_balances on cancel: put each employee's AL back to
	the opening this payroll was calculated from.

	Only balances this payroll last wrote (as_on_date = its To Date) are
	touched. If a later payroll has already rolled a balance on, restoring
	would wipe out that payroll's closing, so the cancel is refused until the
	later payroll is cancelled first.
	"""
	later, restore = [], []
	for r in doc.employees:
		bal = frappe.db.get_value("OTPL Employee Leave Balance", {"employee": r.employee},
		                          ["name", "as_on_date"], as_dict=True)
		if not bal or not bal.as_on_date:
			continue
		if getdate(bal.as_on_date) > getdate(doc.to_date):
			later.append("{0} (balance as on {1})".format(r.employee, bal.as_on_date))
		elif getdate(bal.as_on_date) == getdate(doc.to_date):
			restore.append((bal.name, _opening_al(r)))

	if later:
		frappe.throw(
			_("A later payroll has already carried these employees' AL forward. Cancel "
			  "that payroll first, so this one can restore the AL it used:")
			+ "<br><br>" + "<br>".join("• " + e for e in later),
			title=_("AL Balance Already Rolled Forward"),
		)

	for name, opening in restore:
		frappe.db.set_value("OTPL Employee Leave Balance", name, {
			"al_balance": opening,
			"as_on_date": add_days(doc.from_date, -1),
		}, update_modified=True)
	al_policy.cancel_payroll_movements(doc.name)


# -----------------------------------------------------------------------------
# Calculation trace (used by the "View Calculation" dialog in the UI)
# -----------------------------------------------------------------------------
@frappe.whitelist()
def get_calculation_trace(doc, employee):
	"""Return a human-readable, step-by-step breakdown of how each column
	was computed for a single employee.

	This is intentionally a thin wrapper around the same code path used by
	``calculate_payroll`` so the dialog always reflects the live formulas.
	"""
	doc = frappe.parse_json(doc) if isinstance(doc, str) else doc
	from_date = getdate(doc.get("from_date"))
	to_date = getdate(doc.get("to_date"))
	if not from_date or not to_date:
		frappe.throw(_("From Date and To Date are required"))
	days_in_period = (to_date - from_date).days + 1
	days_in_month = monthrange(from_date.year, from_date.month)[1]

	emp_rows = _fetch_employees_by_ids([employee])
	if not emp_rows:
		frappe.throw(_("Employee {0} not found").format(employee))
	emp = emp_rows[0]

	# Dummy-employee parent: if another Employee has dummy_employee=this,
	# we need that parent's data too so we can override Q.
	parent_map = _fetch_dummy_parents([employee])
	parent_id = parent_map.get(employee)
	parent_emp = None
	if parent_id:
		parent_rows = _fetch_employees_by_ids([parent_id])
		parent_emp = parent_rows[0] if parent_rows else None

	ids_for_fetch = [employee] + ([parent_id] if parent_id else [])
	emps_for_fetch = [emp] + ([parent_emp] if parent_emp else [])

	# Gross salary override (same rule as calculate_payroll): latest Employee
	# Gross Salary record with date <= from_date, else the Employee field.
	gross_override_map = _fetch_latest_gross_salary(ids_for_fetch, from_date)
	_apply_gross_override(emps_for_fetch, gross_override_map)

	att_map = _fetch_attendance_aggregates(ids_for_fetch, from_date, to_date)
	lookahead_map = _fetch_lookahead_presentish(ids_for_fetch, to_date)
	lookbehind_map = _fetch_lookbehind_presentish(ids_for_fetch, from_date)
	leave_map = _fetch_approved_leaves(ids_for_fetch, from_date, to_date)
	travelling_map = _fetch_travelling_dates(ids_for_fetch, from_date, to_date)
	holidays_by_emp = _fetch_holidays_per_employee(emps_for_fetch, from_date, to_date)
	holiday_margin_by_emp = _fetch_holidays_per_employee(
		emps_for_fetch,
		from_date - timedelta(days=QUALIFY_MARGIN_DAYS),
		to_date + timedelta(days=QUALIFY_MARGIN_DAYS))
	balance_map = _fetch_leave_balances(ids_for_fetch)
	cl_balance_map = _fetch_cl_balances(ids_for_fetch, from_date)
	cl_generated_map = _fetch_holiday_cl_credits(ids_for_fetch, from_date, to_date)
	lwp_map = _fetch_lwp_leave_dates(ids_for_fetch, from_date, to_date)
	tds_map = _fetch_tds(ids_for_fetch, from_date)
	advance_map = _fetch_advance_balances(ids_for_fetch, from_date, to_date)
	payable_balance_map = _fetch_payroll_payable_balance(ids_for_fetch, to_date)
	al_eligible_emps = _fetch_al_eligible_employees(ids_for_fetch)
	al_eligible_bls = _fetch_al_eligible_business_lines()
	al_rule_emps = _fetch_al_rule_employees(emps_for_fetch, from_date)
	cl_credited_map = _fetch_cl_credited_holidays(ids_for_fetch, from_date, to_date)
	al_booked_map = _fetch_al_booked_dates(ids_for_fetch, from_date, to_date)
	holiday_rule_map = _fetch_holiday_rule_context(emps_for_fetch, from_date, to_date)

	att = att_map.get(employee, {})
	leaves = leave_map.get(employee, {"full_leave_dates": set(), "half_leave_dates": set(), "short_leave_count": 0})
	holiday_dates = holidays_by_emp.get(employee, set())
	balance = balance_map.get(employee, {})
	cl_bal = cl_balance_map.get(employee, 0.0)
	cl_gen = cl_generated_map.get(employee, 0.0)
	lwp = lwp_map.get(employee, set())
	tds = tds_map.get(employee, 0.0)
	advance = advance_map.get(employee, {"full": 0.0, "part": 0.0})
	payable_balance = payable_balance_map.get(employee, 0.0)
	al_eligible = (employee in al_eligible_emps) and (emp.get("business_line") in al_eligible_bls)

	# If this employee is a dummy of another, compute parent's payable_days
	# and override Q for the dummy.
	payable_days_override = None
	if parent_emp:
		parent_row = _calculate_employee(
			parent_emp, from_date=from_date, to_date=to_date,
			days_in_period=days_in_period,
			att=att_map.get(parent_id, {}),
			lookahead_presentish=lookahead_map.get(parent_id, set()),
			lookbehind_presentish=lookbehind_map.get(parent_id, set()),
			leaves=leave_map.get(parent_id, {"full_leave_dates": set(), "half_leave_dates": set(), "short_leave_count": 0}),
			holiday_dates=holidays_by_emp.get(parent_id, set()),
			balance=balance_map.get(parent_id, {}),
			cl_balance=cl_balance_map.get(parent_id, 0.0),
			cl_generated=cl_generated_map.get(parent_id, 0.0),
			lwp_dates=lwp_map.get(parent_id, set()),
			neighbour_holidays=holiday_margin_by_emp.get(parent_id, set()),
			travelling_dates=travelling_map.get(parent_id, set()),
			tds=tds_map.get(parent_id, 0.0),
			advance=advance_map.get(parent_id, {"full": 0.0, "part": 0.0}),
			payable_balance=payable_balance_map.get(parent_id, 0.0),
			al_eligible=(parent_id in al_eligible_emps and parent_emp.get("business_line") in al_eligible_bls),
			al_rule=(parent_id in al_rule_emps),
			cl_credited_holidays=cl_credited_map.get(parent_id, set()),
			al_booked_dates=al_booked_map.get(parent_id, set()),
			holiday_rule=holiday_rule_map.get(parent_id),
		)
		payable_days_override = parent_row["payable_days"]

	row = _calculate_employee(
		emp, from_date=from_date, to_date=to_date,
		days_in_period=days_in_period, att=att, leaves=leaves,
		lookahead_presentish=lookahead_map.get(employee, set()),
		lookbehind_presentish=lookbehind_map.get(employee, set()),
		holiday_dates=holiday_dates, balance=balance, tds=tds,
		advance=advance, cl_balance=cl_bal, cl_generated=cl_gen, lwp_dates=lwp,
		neighbour_holidays=holiday_margin_by_emp.get(employee, set()),
		travelling_dates=travelling_map.get(employee, set()),
		payable_balance=payable_balance,
		al_eligible=al_eligible,
		al_rule=(employee in al_rule_emps),
		cl_credited_holidays=cl_credited_map.get(employee, set()),
		al_booked_dates=al_booked_map.get(employee, set()),
		holiday_rule=holiday_rule_map.get(employee),
		payable_days_override=payable_days_override,
		payable_days_source=parent_id,
	)

	# A submitted payroll is history, not a forecast. Submitting it rolled each
	# row's Closing AL into OTPL Employee Leave Balance (so the live "opening"
	# is already next month's) and posted its own salary voucher into the
	# payable ledger (so a live Col AD would include this payroll's own credit).
	# Recomputing from today's data therefore disagrees with what was booked.
	# Show the saved row instead, and restate the inputs the explanations quote
	# so every line agrees with it.
	saved = _saved_payroll_row(doc, employee)
	live_drift = []
	if saved:
		for field in TRACE_SAVED_FIELDS:
			live_val, saved_val = flt(row.get(field)), flt(saved.get(field))
			if flt(live_val - saved_val, 2):
				live_drift.append((field, live_val, saved_val))
			# Counts (AL generated, absent days) print as whole numbers.
			if isinstance(row.get(field), int) and saved_val.is_integer():
				saved_val = int(saved_val)
			row[field] = saved_val
		emp["gross_salary"] = flt(saved.gross_salary)
		emp["basic_salary"] = flt(saved.basic_salary)
		advance = {"full": flt(saved.full_advance_adjustment),
		           "part": flt(saved.part_advance_adjustment)}
		# AD = payable balance - AB, so the balance the payroll saw is AD + AB.
		payable_balance = flt(saved.expenses_balance) + flt(saved.part_advance_adjustment)
		# O = opening CL + CL earned - M
		cl_bal = flt(saved.balance_cl) - flt(row.get("cl_generated")) + flt(saved.adjusted_from_cl)

	# --- Pretty-print helpers -------------------------------------------------
	def _f(v):
		return "{0:.2f}".format(flt(v))

	# Whatever Col H lost beyond the additive terms. Nothing subtracts from Col H
	# any more except the floor at 0, so this is normally 0 — kept as a guard so
	# the breakdown never silently fails to add up.
	_h_resid = (row["non_holiday_present"] + row["qualified_holidays"]
	            - 2 * flt(att.get("false_attendance_count", 0)) - row["days_worked"])

	staff_type = emp.get("staff_type")
	location = emp.get("location")
	is_worker_site = (staff_type == "Worker" and location == "Site")
	is_worker_field_site = (staff_type in ("Worker", "Field") and location == "Site")
	is_worker_haridwar = (staff_type == "Worker" and location == "Haridwar")
	is_worker_noida_or_hwr = (staff_type == "Worker" and location in ("Noida", "Haridwar"))
	is_driver = (staff_type == "Driver")
	ot_eligible = is_worker_noida_or_hwr or is_driver

	present_dates = att.get("present_dates", set())
	half_day_dates = att.get("half_day_dates", set())
	absent_dates = att.get("absent_dates", set())
	processed_dates = att.get("processed_dates", set())
	working_hours = flt(att.get("working_hours", 0.0))
	false_count = att.get("false_attendance_count", 0)
	approved_full = len(leaves.get("full_leave_dates", set()))
	approved_half = len(leaves.get("half_leave_dates", set()))
	short_n = leaves.get("short_leave_count", 0)

	# Raw (pre-dedup) non-holiday component counts, for the Col H breakdown.
	half_leave_dates = leaves.get("half_leave_dates", set())
	full_leave_dates = leaves.get("full_leave_dates", set())
	nh_present = len([d for d in present_dates if d not in holiday_dates])
	nh_half = len([d for d in half_day_dates if d not in holiday_dates])
	nh_half_leave = len([d for d in half_leave_dates if d not in holiday_dates])

	cl_balance = flt(cl_bal)
	al_balance = _stored_al_balance(balance)
	if saved:
		al_balance = _opening_al(saved)
	full_adv = flt(advance.get("full", 0.0))
	part_adv = flt(advance.get("part", 0.0))

	is_field_al = (staff_type == "Field")
	is_rule_al = (row.get("al_mode") == "Business Line AL Rule")
	# Holiday rule: for people without AL, holidays inside leave are not leave
	# days (the same leave_days _calculate_employee pays from CL).
	if row.get("holiday_rule") and not row.get("al_mode"):
		full_leave_dates = full_leave_dates - _rule_holidays(holiday_dates)
		approved_full = len(full_leave_dates)
	al_reason = []
	if not is_worker_site:
		al_reason.append("not Worker@Site")
	if employee not in al_eligible_emps:
		al_reason.append("no OTPL Employee Leave Balance row")
	if emp.get("business_line") not in al_eligible_bls:
		al_reason.append("Business Line not AL-eligible")

	steps = [
		{
			"section": "Source",
			"items": [
				("Employee", "{0} ({1})".format(emp.get("employee_name"), employee)),
				("Sales Order / Business", "{0} / {1}".format(emp.get("sales_order") or "-", emp.get("business_line") or "-")),
				("Staff Type / Location", "{0} / {1}".format(staff_type or "-", location or "-")),
				("Period", "{0} → {1} ({2} days selected; {3} days in month)".format(from_date, to_date, days_in_period, days_in_month)),
				("UAN No / ESIC No", "{0} / {1}".format(emp.get("uan_no") or "-", emp.get("esic_no") or "-")),
				("Gross (Rate of Wages)",
				 "{0}  —  {1}".format(
					_f(emp.get("gross_salary")),
					"from Employee Gross Salary dated {0}".format(gross_override_map[employee]["date"].strftime("%d-%b-%Y"))
					if gross_override_map.get(employee)
					else "from Employee master (no Employee Gross Salary on/before {0})".format(from_date.strftime("%d-%b-%Y")))),
				("Basic Salary",
				 "{0}  —  {1}".format(
					_f(emp.get("basic_salary")),
					"half of the Employee Gross Salary amount"
					if gross_override_map.get(employee)
					else "from Employee master")),
				("Wage Bands (ESS Location)",
				 "Min Wages {0} | Max Wage PF {1} | Max Wage ESIC {2}"
				 .format(_f(emp.get("min_wages")), _f(emp.get("max_wage_pf")), _f(emp.get("max_wage_esic")))),
				("No Validation / Override Basic",
				 "{0} / {1}".format(cint(emp.get("no_validation")), _f(emp.get("no_validation_base_salary")))),
				("Opening AL (as at this payroll)",
				 "{0}  —  {1}  (OTPL Employee Leave Balance now holds {2}: this payroll's closing, "
				 "rolled forward on submit)"
				 .format(_f(al_balance),
				         "saved on the payroll row" if flt(saved.get("opening_al")) else
				         "Closing AL + Adjusted from AL − AL Generated{0}".format(
				             "; Field staff forfeited the unused rest, so the true opening may "
				             "have been higher" if (is_field_al and (full_leave_dates or half_leave_dates))
				             else ""),
				         _f(balance.get("al_balance") or 0))
				 if saved else
				 "al_balance={0} | year_opening_al={1} | effective opening={2}"
				 .format(_f(balance.get("al_balance") or 0),
				         _f(balance.get("year_opening_al") or 0),
				         _f(al_balance))),
				("Holiday list dates in period", str(len(holiday_dates))),
				("AL Calculation",
				 "ENABLED (Field staff rule: AL per qualifying holiday, forfeited on any leave)"
				 if is_field_al else
				 "ENABLED (Business Line AL Rule: {0} + {1} + {2} is set on the Business Line's "
				 "AL Rules — AL replaces work-on-holiday CL; leave is paid from AL first, then CL)"
				 .format(emp.get("business_line"), location, staff_type)
				 if is_rule_al else
				 ("ENABLED" if al_eligible else "DISABLED — " + ", ".join(al_reason
				  + ([] if is_worker_site else ["no Business Line AL Rule for {0} + {1} + {2}".format(
				      emp.get("business_line") or "-", location or "-", staff_type or "-")])))),
			],
		},
		{
			"section": "Attendance",
			"items": [
				("Attendance Processed (excl. false)", str(len(processed_dates))),
				("Present days", str(len(present_dates))),
				("Work on Holiday (CL credited, pay unaffected)",
				 "{0}  —  {1}".format(
				     _f(row.get("work_on_holiday", 0)),
				     ("holiday(s) worked (Present=1 / Half Day=0.5). NOT deducted from Days Worked — "
				      "the day is paid as part of the month; a worked QUALIFYING holiday earns AL "
				      "(Col G) as a comp-off on top, NOT Casual Leave (Business Line AL Rule)"
				      if is_rule_al else
				      "holiday(s) worked (Present=1 / Half Day=0.5). NOT deducted from Days Worked — "
				      "the day is paid as part of the month; a worked QUALIFYING holiday also earns "
				      "Casual Leave as a comp-off on top"
				      if staff_type not in CL_ENCASHMENT_ONLY_STAFF_TYPES else
				      "holiday(s) worked (Present=1 / Half Day=0.5). {0} staff earn NO work-on-holiday "
				      "Casual Leave; the day is paid as part of the month".format(staff_type))
				     if not is_driver else "N/A (Driver — flat OT instead)")),
				("Out of station (approved Travelling CL)",
				 "{0}  —  {1}".format(
				     row.get("driver_out_of_station_days", 0),
				     "working day(s) spent out of station; each adds a flat ₹{0:.0f} on top of that day's "
				     "checkout band (worked holidays excluded — they take the flat holiday rate)"
				     .format(DRIVER_OUT_OF_STATION_OT)
				     if is_driver else "N/A (Driver rule only)")),
				("Half Days (status = Half Day) — leave half-days only", str(len(half_day_dates))),
				("Absent days", str(len(absent_dates))),
				("Absent days with no check-in / check-out (Col L source)",
				 str(len(att.get("absent_no_punch_dates", set())))),
				("Late Entry marks", str(row.get("late_entry_count", 0))),
				("Early Exit marks", str(row.get("early_exit_count", 0))),
				("Late + Early total (for the count rule)", str(row.get("late_early_total", 0))),
				("Extra Late Entry marks", str(row.get("extra_late_entry_count", 0))),
				("Extra Early Exit marks", str(row.get("extra_early_exit_count", 0))),
				("Extra Late + Extra Early total", "{0}  →  ÷2 = {1} day(s)".format(
					row.get("extra_late_entry_count", 0) + row.get("extra_early_exit_count", 0),
					_f(row.get("extra_late_half_days", 0)))),
				("Total working hours (Attendance.working_hours)", "{0:.2f}".format(working_hours)),
				("Present-ish in next month (first ≤3 days, for end-of-period holidays)",
				 str(len(lookahead_map.get(employee, set())))),
				("Present-ish in previous month (last ≤3 days, for start-of-period holidays)",
				 str(len(lookbehind_map.get(employee, set())))),
				("False attendances", str(false_count) + " (deducts 2 days each)"),
			],
		},
		{
			"section": "Approved Leaves (OTPL Leave)",
			"items": [
				("Approved full-day leaves (used for CL/AL adj.)", str(approved_full)),
				("Approved half-day leaves (from OTPL Leave, half_day=1)", str(approved_half)),
				("Approved short leaves", str(short_n)),
			],
		},
		{
			"section": "Computed Columns",
			"items": [
				("(G) AL Generated",
				 "{0}  —  {1}{2}".format(
				     row["al_generated"],
				     "one per qualifying holiday WORKED (Present = 1, Half Day = 0.5), in place of the "
				     "work-on-holiday CL; a holiday that already earned CL earns no AL"
				     if is_rule_al else
				     "one per qualifying holiday ({0}-working-day rule; Col H uses the holiday rule) "
				     "not marked Leave / Absent".format(QUALIFY_WORKING_DAYS)
				     if (is_field_al or al_eligible) else "0 (AL disabled)",
				     (": " + row["al_generated_on"]) if row.get("al_generated_on") else "")),
				("(H) Days Worked",
				 "{dw} = non-holiday present-ish {nhp} + qualifying holidays {qh}{drv} − 2×{fc} false attendance"
				 .format(dw=_f(row["days_worked"]), nhp=row["non_holiday_present"],
				         qh=row["qualified_holidays"],
				         drv=(" − {0} (floored at 0)".format(_f(_h_resid))
				              if _h_resid else ""),
				         fc=false_count)),
				("    ↳ non-holiday present-ish ({0})".format(row["non_holiday_present"]),
				 "present {p} + half-day attendance {h} + approved half-day leave {hl}, de-duplicated by date = {nhp}"
				 "  (a Half Day counts as a FULL day here; its 0.5-day impact is taken separately in Col K)"
				 .format(p=nh_present, h=nh_half, hl=nh_half_leave, nhp=row["non_holiday_present"])),
				("    ↳ qualifying holidays ({0})".format(row["qualified_holidays"]),
				 "{qh} of {th} holiday(s) qualify — the employee must be present on AT LEAST ONE of the "
				 "{n} WORKING days BEFORE the holiday AND on AT LEAST ONE of the {n} WORKING days AFTER it "
				 "(Present / Half Day, or an approved half-day leave; days in the adjacent month are "
				 "included). The window counts WORKING days: other HOLIDAYS are SKIPPED OVER and do not use "
				 "up a slot, so the walk lands on the next {n} days the employee was rostered to work. "
				 "Holidays are the ONLY thing skipped — a leave day, an Absent day, or a day with no "
				 "attendance marked all USE UP a slot without counting as presence, so {n} straight leave "
				 "days on one side disqualify the holiday. "
				 "This employee's attendance is processed up to {cut}, so holidays after that date are not "
				 "counted at all."
				 .format(qh=row["qualified_holidays"], th=len(holiday_dates),
				         n=QUALIFY_WORKING_DAYS,
				         cut=(max(processed_dates).strftime("%d-%b-%Y")
				              if processed_dates else "(nothing processed)"))
				 if not row.get("holiday_rule") else
				 "{qh} of {th} holiday(s) paid{on}. Holiday rule: paid if the "
				 "employee worked (Present / Half Day, or an approved half-day leave) or was on PAID "
				 "leave (Casual Leave, or AL) on the LAST working day before it OR the FIRST working day "
				 "after it, other holidays stepped over; unpaid only if absent / Leave Without Pay / not "
				 "worked on BOTH. A holiday inside leave is judged the same way and is not a leave day — "
				 "except for AL staff, whose AL pays the leave days in date order with holidays counted "
				 "in; only a holiday the AL did not reach is judged. None before Date of Joining or after "
				 "a real relieving date. (AL earned, Col G, still uses the old {n}-working-day rule.){nd}"
				 .format(qh=row["qualified_holidays"], th=len(holiday_dates),
				         on=(": " + row["paid_holiday_dates"]) if row.get("paid_holiday_dates") else "",
				         n=QUALIFY_WORKING_DAYS,
				         nd=("  NOT DECIDED (submit blocked until the working day after is "
				             "processed): " + row["holidays_not_decided"])
				            if row.get("holidays_not_decided") else "")),
				("(I) Late + Early marks (drives the count rule)",
				 "{tot} = Late Entry {le} + Early Exit {ee}  →  rule (half≥{h}, full≥{f}, +0.5 beyond {t}) = {lmv} day(s)"
				 .format(tot=row.get("late_early_total", 0),
				         le=row.get("late_entry_count", 0), ee=row.get("early_exit_count", 0),
				         h=cint(emp.get("late_count_for_half_day")) or 3,
				         f=cint(emp.get("late_count_for_full_day")) or 5,
				         t=cint(emp.get("treat_late_as_half_day_after")) or 5,
				         lmv=_f(row.get("late_mark_deduction", 0)))),
				("(J) Extra Late + Extra Early marks",
				 "{tot} = Extra Late Entry {el} + Extra Early Exit {ee}  →  ÷2 = {xh} day(s)"
				 .format(el=row.get("extra_late_entry_count", 0),
				         ee=row.get("extra_early_exit_count", 0),
				         tot=row.get("extra_late_entry_count", 0) + row.get("extra_early_exit_count", 0),
				         xh=_f(row.get("extra_late_half_days", 0)))),
				("(K) Total days deducted",
				 "{total} day(s) = half-day leaves ({ah}×0.5={ahv}) + late/early rule ({lmv}) + extra late/early ({xh})"
				 .format(total=_f(row["late_deduction_days"]),
				         ah=approved_half, ahv=_f(approved_half * 0.5),
				         lmv=_f(row.get("late_mark_deduction", 0)),
				         xh=_f(row.get("extra_late_half_days", 0)))),
				("(L) Absent w/o info",
				 "{0}  —  Absent with no check-in / check-out (excl. false) − qualifying "
				 "holidays on those days ({1}). A missing-punch Absent is not counted. "
				 "For information only: not deducted from Q, as an absent day is already "
				 "not in H (one day per absence)".format(
				     row["absent_no_info_days"], row.get("absent_on_qualifying_holiday", 0))),
				("(M) Adjusted from CL",
				 "0.00  —  {0} staff: CL is kept for year-end encashment, never adjusted "
				 "against leave".format(staff_type)
				 if staff_type in CL_ENCASHMENT_ONLY_STAFF_TYPES else
				 "{0}  —  min(days booked as Casual Leave {1}, CL available {2}). AL is used first: "
				 "OTPL Leave kept the {3} day(s) AL could cover on the OTPL Leave itself (no Leave "
				 "Application), so CL pays only the days it was actually booked for.".format(
				     _f(row["adjusted_from_cl"]),
				     len(full_leave_dates - lwp - al_booked_map.get(employee, set())),
				     _f(cl_balance + row.get("cl_generated", 0)),
				     len(al_booked_map.get(employee, set()) & full_leave_dates))
				 if is_rule_al else
				 ("{0}  —  adjustable={1} (approved full-day {2} − Leave Without Pay {3}), AL Bal={4}, "
				  "CL available={5} (opening {6} + earned this period {7}); CL covers up to 2 of "
				  "(adjustable−AL Bal). Absent (Col L) is NOT netted here."
				  .format(_f(row["adjusted_from_cl"]), approved_full - len(lwp & full_leave_dates),
				          approved_full, len(lwp & full_leave_dates),
				          _f(al_balance if al_eligible else 0),
				          _f(cl_balance + row.get("cl_generated", 0)), _f(cl_balance),
				          _f(row.get("cl_generated", 0))))),
				("(N) Adjusted from AL",
				 "{0}  —  {1}".format(
				     _f(row["adjusted_from_al"]),
				     "min(AL available {0} = opening {1} + earned {2}, leave days {3} incl. LWP{4})".format(
				         _f(flt(al_balance) + flt(row["al_generated"])), _f(al_balance),
				         row["al_generated"], approved_full,
				         " − days paid from CL {0}".format(_f(row["adjusted_from_cl"]))
				         if (is_rule_al and flt(row["adjusted_from_cl"])) else "")
				     if (is_field_al or is_rule_al) else
				     ("min(AL Bal {0}, approved {1})".format(_f(al_balance), approved_full)
				      if al_eligible else "0 (AL disabled)"))),
				("(O) Balance CL",
				 "{0} = opening {1} + work-on-holiday CL earned this period {2} − adjusted {3}"
				 .format(_f(row["balance_cl"]), _f(cl_balance),
				         _f(row.get("cl_generated", 0)), _f(row["adjusted_from_cl"]))),
				("(P) Closing AL",
				 "{0}  —  {1}".format(
				     _f(row["closing_al"]),
				     ("0.00 — Field staff forfeit the WHOLE AL balance in any period they take "
				      "approved leave (use-it-or-lose-it); opening {0} + earned {1} was available"
				      .format(_f(al_balance), row["al_generated"])
				      if (leaves.get("full_leave_dates") or leaves.get("half_leave_dates"))
				      else "{0} + {1} − {2} (no leave taken, balance carries forward)".format(
				          _f(al_balance), row["al_generated"], _f(row["adjusted_from_al"])))
				     if is_field_al else
				     ("{0} + {1} − {2}".format(_f(al_balance), row["al_generated"], _f(row["adjusted_from_al"]))
				      if (al_eligible or is_rule_al) else "0 (AL disabled)"))),
				("(Q) Payable Days",
				 "{0}  —  {1}".format(_f(row["payable_days"]),
				                       "TAKEN FROM PARENT employee {0} (this employee is set as that employee's dummy_employee)".format(parent_id)
				                       if parent_id else
				                       "H({0}) − K({1}) + M({2}) + N({3})   (L {4} not deducted: absent days are already not in H)"
				                       .format(_f(row["days_worked"]),
				                               _f(row["late_deduction_days"]),
				                               _f(row["adjusted_from_cl"]), _f(row["adjusted_from_al"]),
				                               row["absent_no_info_days"]))),
				("(R) Salary Amount",
				 "{0} = (Gross {1} / {2} days-in-month) × Q {3}"
				 .format(_f(row["salary_amount"]), _f(emp.get("gross_salary")),
				         days_in_month, _f(row["payable_days"]))),
				("(S) OT/HRA/Petrol",
				 "{0}  —  {1}".format(_f(row["ot_hra_petrol"]),
				                      ("Driver rule (₹): holidays actually worked × ₹{hol:.0f} "
				                       "+ checkout bands (₹{hr:.0f} per hour slot started after 19:30, so ≤19:30 ₹0 / "
				                       "≤20:30 ₹100 / ≤21:30 ₹200 / ≤22:30 ₹300 / ≤23:30 ₹400; after 23:30 "
				                       "flat ₹{flat:.0f} with no bands on top) — all of that local or out of "
				                       "station alike — + ₹{oos:.0f} × {oosd} out-of-station working day(s), "
				                       "stacked on top of the band."
				                       .format(hol=DRIVER_HOLIDAY_OT, hr=DRIVER_OT_PER_HOUR,
				                               flat=DRIVER_OT_FLAT, oos=DRIVER_OUT_OF_STATION_OT,
				                               oosd=row.get("driver_out_of_station_days", 0))
				                       if is_driver else
				                       "OT hours {4} = [working_hours({0:.2f}) + qualifying-holidays({1}) × 8 + approved "
				                       "leave hours {5}] − (H({2}) × 8) ; amount = OT × Gross/({3}×8). Leave hours = "
				                       "{6} half-day leave(s) × 4 + {7} short leave(s) × 2: hours the leave already "
				                       "covers, so OT does not deduct the leave a second time.{8}"
				                       .format(working_hours, row["qualified_holidays"], _f(row["days_worked"]), days_in_month,
				                               _f(row.get("ot_hours", 0)), _f(row.get("ot_leave_hours", 0)),
				                               len(half_leave_dates - holiday_dates),
				                               len(leaves.get("short_leave_dates", set()) - half_leave_dates
				                                   - full_leave_dates - holiday_dates),
				                               (" working_hours includes the worked half of {0} half day(s) taken "
				                                "from check-ins ({1}), as their attendance carries no hours."
				                                .format(len(att.get("half_day_checkin_hours") or {}),
				                                        ", ".join("{0} {1}:{2:02d} ({3:.2f}h)".format(
				                                                      d.strftime("%d-%b"), int(round(h * 60)) // 60,
				                                                      int(round(h * 60)) % 60, h) for d, h in
				                                                  sorted((att.get("half_day_checkin_hours") or {}).items()))))
				                               if att.get("half_day_checkin_hours") else ""))
				                      if ot_eligible else "N/A (only Worker@Noida/Haridwar or Driver)")),
				("(T) Incentive",
				 "{0}  —  {1}".format(_f(row["incentive"]),
				                      "Worker@Haridwar: H (Days Worked) ≥ {0} ⇒ ₹200".format(days_in_month)
				                      if is_worker_haridwar else "N/A")),
				("(U) Total Salary Due", "{0} = R + S + T{1}".format(
					_f(row["total_salary_due"]),
					"  (R negative ⇒ V–Z forced to 0)" if flt(row["salary_amount"]) < 0 else "")),
				("(V) PF Employee",
				 "{0}  —  {1}".format(_f(row["pf_employee_share"]),
				                      ("(PF basic / {0}) × Q × 12%  [basic={1}, band {2}–{3}; no_validation={4}, override_basic={5}]"
				                       .format(days_in_month, _f(emp.get("basic_salary")),
				                               _f(emp.get("min_wages")), _f(emp.get("max_wage_pf")),
				                               cint(emp.get("no_validation")), _f(emp.get("no_validation_base_salary"))))
				                      if emp.get("uan_no") else "0 (no UAN)")),
				("(W) ESIC Employee",
				 "{0}  —  {1}".format(_f(row["esic_employee_share"]),
				                      ("(ESIC basic / {0}) × Q × 0.75%  [basic={1}, band {2}–{3}; capped at max_wage_esic when basic exceeds it]"
				                       .format(days_in_month, _f(emp.get("basic_salary")),
				                               _f(emp.get("min_wages")), _f(emp.get("max_wage_esic"))))
				                      if emp.get("esic_no") else "0 (no ESIC)")),
				("(X) TDS", "{0}  —  from OTPL Employee Investment".format(_f(row["tds"]))),
				("(Y) PF Employer", "{0} = V × 13/12".format(_f(row["pf_employer_share"]))),
				("(Z) ESIC Employer", "{0} = W × 3.25/0.75".format(_f(row["esic_employer_share"]))),
				("(AA) Full Advance Salary Adjustment",
				 "{0}  —  GL balance on full-advance account as on {1}".format(_f(full_adv), to_date)),
				("(AB) Part Advance Salary Adjustment",
				 "{0}  —  sum of submitted Journal Entries (purpose='Part Advance Salary Adjustment', account=part-advance-account) posted on last day of selected month ({1}) where employee is the party"
				 .format(_f(part_adv), get_last_day(from_date))),
				("(AC) Net Payable", "{0} = U − V − W − X − AA − AB".format(_f(row["net_amount_payable"]))),
				("(AD) Expenses (Payroll Payable balance)",
				 "{0} = payroll-payable balance as on {1} ({2}, debit − credit) − AB"
				 .format(_f(row["expenses_balance"]), to_date, _f(payable_balance))),
				("(AE) Extra Allowance",
				 "{0} = TADA {1} + HRA {2} + Conv {3} + Tel {4}  "
				 "[HRA {5} and Conv {6} monthly × Q / {7}, bounded 0–100%]"
				 .format(_f(row.get("extra_allowance", 0)),
				         _f(row.get("tada_amount", 0)),
				         _f(row.get("hra_amount", 0)),
				         _f(row.get("conveyance_amount", 0)),
				         _f(row.get("telephone_amount", 0)),
				         _f(emp.get("hra_amount")),
				         _f(emp.get("conveyance_amount")),
				         days_in_month)),
				("(AF) Net Amount to Pay", "{0} = AC − AD + AE".format(_f(row["net_amount_to_pay"]))),
			],
		},
	]

	if saved:
		steps.insert(0, {
			"section": "Basis",
			"items": [(
				"Values shown",
				"Saved on {0} (submitted) — the amounts the journal entries were booked from. "
				"Attendance and leave counts below are read live and only explain them."
				.format(doc.get("name")),
			)],
		})
		if live_drift:
			steps.append({
				"section": "Recalculating today would give (for information only)",
				"items": [
					("({0})".format(f), "{0}  (saved {1})".format(_f(live), _f(sv)))
					for f, live, sv in live_drift
				] + [(
					"Why",
					"Expected after submit: the AL balance was rolled forward and this "
					"payroll's own voucher is now in the payable ledger. Any other "
					"difference means attendance, leave, salary or advances were "
					"changed after this payroll was submitted.",
				)],
			})
	return {"steps": steps}


# Saved OTPL Payroll Detail columns the trace reports for a submitted payroll.
TRACE_SAVED_FIELDS = (
	"al_generated", "days_worked", "work_on_holiday", "extra_late_half_days",
	"late_deduction_days", "absent_no_info_days", "adjusted_from_cl",
	"adjusted_from_al", "balance_cl", "closing_al", "payable_days",
	"salary_amount", "working_hours", "ot_hra_petrol", "incentive",
	"total_salary_due", "pf_employee_share", "esic_employee_share", "tds",
	"pf_employer_share", "esic_employer_share", "full_advance_adjustment",
	"part_advance_adjustment", "net_amount_payable", "expenses_balance",
	"tada_amount", "hra_amount", "conveyance_amount", "telephone_amount",
	"extra_allowance", "net_amount_to_pay",
)


def _saved_payroll_row(doc, employee):
	"""The employee's saved row on a submitted (or cancelled) OTPL Payroll, else
	None - a draft keeps the live recalculation, which previews Calculate."""
	name = doc.get("name")
	if not name or not frappe.db.exists("OTPL Payroll", name):
		return None
	if cint(frappe.db.get_value("OTPL Payroll", name, "docstatus")) < 1:
		return None
	rows = frappe.get_all(
		"OTPL Payroll Detail",
		filters={"parenttype": "OTPL Payroll", "parent": name, "employee": employee},
		fields=["*"],
		limit=1,
	)
	return rows[0] if rows else None


# -----------------------------------------------------------------------------
# Hand-off to accounting (Employee Salary -> Journal Entries)
# -----------------------------------------------------------------------------
def _sync_order_allocations(doc):
	"""Refresh the order allocation table so it always matches the rows.

	Kept in validate (rather than only at Calculate time) because the user
	may hand-edit salary figures afterwards; the JEs must follow whatever
	the sheet actually says.
	"""
	if not doc.get("employees"):
		doc.set("order_allocations", [])
		return

	emp_ids = [r.employee for r in doc.employees if r.employee]
	order_days_map = _fetch_order_days(emp_ids, getdate(doc.from_date), getdate(doc.to_date))
	rows = [
		{
			"employee": r.employee,
			"employee_name": r.employee_name,
			"sales_order": r.sales_order,
			"payable_days": r.payable_days,
			"salary_amount": r.salary_amount,
			"total_salary_due": r.total_salary_due,
		}
		for r in doc.employees
	]
	allocations = _build_order_allocations(rows, order_days_map)

	doc.set("order_allocations", [])
	for a in allocations:
		doc.append("order_allocations", a)


def _resolve_salary_due_base_data(business_vertical):
	"""Find the Employee Salary Base Data row that books salary expense.

	A vertical has several "Salary Due" base rows (earnest money, inter-company
	transfers, ...). The one that posts wages is the one crediting that
	vertical's Payroll Payable from an expense head, which is also the pair
	Salary Payable Request later reads back off the ledger.

	The debit side is identified by the account's root type, not its name:
	charts spell the head differently ("Salary and Wages USFD - OTPL" against
	"Salary & Wages - USFD - TRS"). Only when a vertical debits more than one
	expense head (e.g. internet expenses as well) does the name break the tie.

	Returns (base_data_name, error_message); exactly one is set.
	"""
	payroll_payable = frappe.db.get_value("Business Line", business_vertical, "payroll_payable")
	if not payroll_payable:
		return None, _("Business Line {0} has no Payroll Payable account set.").format(business_vertical)

	candidates = frappe.db.sql(
		"""SELECT b.name, b.dr_ledger
		   FROM `tabEmployee Salary Base Data` b
		   INNER JOIN `tabAccount` a ON a.name = b.dr_ledger
		   WHERE b.business_vertical = %(vertical)s
		     AND b.purpose = 'Salary Due'
		     AND b.cr_ledger = %(payable)s
		     AND a.root_type = 'Expense'""",
		{"vertical": business_vertical, "payable": payroll_payable},
		as_dict=True,
	)
	if len(candidates) > 1:
		candidates = [
			c for c in candidates
			if "salary" in c.dr_ledger.lower() and "wages" in c.dr_ledger.lower()
		]
		if len(candidates) != 1:
			return None, _(
				"More than one 'Salary Due' Employee Salary Base Data for {0} crediting {1} "
				"from an Expense account; keep exactly one Salary & Wages head."
			).format(business_vertical, payroll_payable)
	if not candidates:
		return None, _(
			"No 'Salary Due' Employee Salary Base Data for {0} crediting {1} "
			"from an Expense account."
		).format(business_vertical, payroll_payable)
	return candidates[0].name, None


def _preflight_cost_centers(by_vertical, alloc_by_emp, default_so, extra_orders=None):
	"""Every sales order about to be booked must resolve to a Cost Center.

	The cost centre is fetched from the sales order, via Cost Center.sales_order
	(Sales Order itself carries no cost centre field). When an order has none,
	the journal entry would silently fall back to the employee's location or,
	for Site and Lucknow staff, to the company default - booking site wages to a
	Noida unit with no warning. Blocking here forces the missing Cost Centers to
	be created instead of quietly mis-costing the payroll.
	"""
	wanted = set()
	for rows in by_vertical.values():
		for row in rows:
			parts = alloc_by_emp.get(row.employee)
			if parts:
				wanted.update(so for so, _amt, _d, _cc in parts)
			elif row.sales_order:
				wanted.add(row.sales_order)
	# Extra allowance rides the same orders and needs the same cost centres,
	# including for employees the wage pass skipped (nothing due, but a TADA
	# or HRA still to book).
	wanted.update(extra_orders or ())
	# The settings-level catch-all is deliberately exempt: employees who worked
	# no order at all are office overhead, and their wages belong on their
	# location's cost center, not on whichever project that default points at.
	wanted.discard(default_so)
	if not wanted:
		return

	covered = {
		r.sales_order for r in frappe.db.sql(
			"""SELECT DISTINCT sales_order FROM `tabCost Center`
			   WHERE sales_order IN %(so)s AND IFNULL(sales_order, '') != ''""",
			{"so": tuple(wanted)}, as_dict=True,
		)
	}
	missing = sorted(wanted - covered)
	if missing:
		frappe.throw(
			_("Cost Center not available for the sales order:")
			+ "<br><br>" + "<br>".join("\u2022 " + so for so in missing),
			title=_("Cost Center Not Available"),
		)


def _preflight_verticals(verticals):
	"""Resolve every vertical's base data up front.

	Booking is all-or-nothing: discovering a misconfigured vertical halfway
	through would leave some verticals posted and the rest not, on a payroll
	already marked as booked. Collect every problem and report them together so
	the whole configuration can be fixed in one pass.
	"""
	resolved = {}
	problems = []
	for vertical in verticals:
		name, error = _resolve_salary_due_base_data(vertical)
		if error:
			problems.append(error)
		else:
			resolved[vertical] = name
	if problems:
		frappe.throw(
			_("Cannot book this payroll until these are configured:")
			+ "<br><br>" + "<br>".join("\u2022 " + p for p in problems),
			title=_("Salary Accounts Not Configured"),
		)
	return resolved


@frappe.whitelist()
def create_salary_entries(payroll):
	"""Book a submitted payroll straight into the ledger.

	One Journal Entry per business vertical carries the whole month: salary
	expense debited per cost center (so the sales-order wise split lands on the
	right order), the payable credited per employee, and the PF/ESIC employee
	and employer legs on the same voucher. Booking employee-by-employee produced
	hundreds of near-identical vouchers for a single payroll run; this keeps one
	reviewable document per vertical.

	Salary Payable Request then reads the balance back off the ledger exactly as
	before - it matches on party, posting date, the payroll payable account and
	purpose 'Salary Due', all of which these vouchers still carry.

	Called automatically from on_submit; also exposed as a button so a run that
	failed on configuration can be retried once the configuration is fixed.
	"""
	doc = frappe.get_doc("OTPL Payroll", payroll) if isinstance(payroll, str) else payroll
	if doc.docstatus != 1:
		frappe.throw(_("Submit the payroll before creating salary entries."))
	if doc.get("salary_entries_created"):
		frappe.throw(
			_("Salary entries already created for this payroll: {0}").format(
				doc.get("employee_salary_entries") or "")
		)

	posting_date = getdate(doc.to_date)
	settings = frappe.get_doc("OTPL Accounting Settings", "OTPL Accounting Settings")
	default_so = settings.get("default_sales_order")

	# employee -> [(sales_order, amount, worked_days, cost_center), ...]
	alloc_by_emp = defaultdict(list)
	for a in doc.get("order_allocations") or []:
		if a.sales_order and flt(a.total_salary_due):
			alloc_by_emp[a.employee].append(
				(a.sales_order, flt(a.total_salary_due, 2), flt(a.worked_days), a.cost_center)
			)

	by_vertical = defaultdict(list)
	skipped = []
	for row in doc.employees:
		due = flt(row.total_salary_due, 2)
		if due <= 0:
			# Nothing to book: these employees owe the company for the period.
			skipped.append("{0} (due {1})".format(row.employee, due))
			continue
		if not row.business_line:
			skipped.append("{0} (no business line)".format(row.employee))
			continue
		by_vertical[row.business_line].append(row)

	fallback_used = []

	# Extra allowance (TADA + HRA + Conveyance + Telephone) never entered Total
	# Salary Due, so the wage vouchers carry none of it; it is collected here
	# and booked on its own voucher per vertical.
	extra_parts, extra_skipped = _collect_extra_allowance_parts(
		doc, settings, default_so, fallback_used)
	extra_orders = {so for _v, _l, parts in extra_parts.values() for so, _amt, _cc in parts}

	# Fail before creating anything if any sales order lacks a Cost Center.
	_preflight_cost_centers(by_vertical, alloc_by_emp, default_so, extra_orders)

	# Cost follows the sales order's own vertical, not the employee's.
	wage_orders = (
		{so for parts in alloc_by_emp.values() for so, _a, _d, _c in parts}
		| {row.sales_order for rows in by_vertical.values() for row in rows if row.sales_order}
	)
	order_vertical = _fetch_order_verticals(wage_orders | extra_orders)
	# Every vertical that will bear WAGES needs its own base data, not just the
	# ones the employees sit under. A vertical reached only through extra
	# allowance is left out: it books off Business Line, not base data.
	bearing = set(by_vertical) | {
		v for so, v in order_vertical.items() if so != default_so and so in wage_orders
	}
	base_data_by_vertical = _preflight_verticals(sorted(bearing))
	# Same promise for the allowance side: resolve every account before a
	# single voucher is written.
	extra_accounts = _preflight_extra_allowance_accounts(sorted({
		_expense_vertical_for(so, employee_vertical, order_vertical, default_so)
		for employee_vertical, _loc, parts in extra_parts.values()
		for so, amount, _cc in parts if flt(amount, 2)
	}))

	created = _build_journal_entries(
		doc, by_vertical, alloc_by_emp, settings, default_so, posting_date,
		fallback_used, order_vertical, base_data_by_vertical,
	)

	if not created and not extra_parts:
		frappe.throw(_("Nothing to book: no employee had a positive Total Salary Due "
		               "or extra allowance."))

	extra_created = _build_extra_allowance_entries(
		doc, extra_parts, order_vertical, default_so, posting_date, extra_accounts)

	# TDS is deliberately NOT posted here. It stays a manual step - the
	# Process TDS Entry button, or a voucher keyed by hand - so the payroll
	# never books a deduction on the user's behalf. The payment request keeps
	# up regardless: it re-reads the ledger on every save and at submit.

	# Payment side: draft only. Releasing money needs the approval role, the
	# bucket and the PE naming series, which are human decisions by design.
	# An employee with nothing due but an allowance still has money to receive,
	# so their vertical needs a request even when no one there had wages due.
	payable_requests, payable_error = _create_salary_payable_requests(
		doc, sorted(set(by_vertical) | {v for v, _l, _p in extra_parts.values()}),
		posting_date)

	log = []
	if created:
		log.append(_("Journal Entries: {0}").format(", ".join(created)))
	if extra_created:
		log.append(_("Extra Allowance Journal Entries: {0}").format(", ".join(extra_created)))
	if payable_requests:
		log.append(_("Salary Payable Request (draft): {0}").format(", ".join(payable_requests)))
	if payable_error:
		log.append(_("Salary Payable Request not created: {0}").format(payable_error))
	if skipped:
		log.append(_("Skipped: {0}").format(", ".join(skipped)))
	if extra_skipped:
		log.append(_("Extra allowance skipped: {0}").format(", ".join(extra_skipped)))
	if fallback_used:
		log.append(_("Booked to the default sales order (no attendance order, no "
		             "Employee master order): {0}").format(", ".join(fallback_used)))

	# Nothing below changes what was booked; it makes gaps visible instead of
	# leaving them to be found at payment time.
	warnings = (_request_coverage_gaps(doc, posting_date) + _unposted_tds_warning(doc)
	            + _zero_gross_warning(doc))
	log.extend(warnings)

	doc.db_set("salary_entries_created", 1)
	doc.db_set("employee_salary_entries", "\n".join(log))
	if warnings:
		frappe.msgprint("<br><br>".join(warnings), title=_("Check Before Paying"),
		                indicator="orange")

	return {
		"created": created,
		"extra_allowance_created": extra_created,
		"payable_requests": payable_requests,
		"payable_error": payable_error,
		"skipped": skipped,
		"extra_skipped": extra_skipped,
		"fallback_used": fallback_used,
	}



# -----------------------------------------------------------------------------
# TDS entries (posted from the OTPL TDS register, separate from the salary JE)
# -----------------------------------------------------------------------------
TDS_PURPOSE = "TDS Due"


@frappe.whitelist()
def create_tds_entries(payroll):
	"""Post the month's TDS for every employee that has an OTPL TDS record.

	The month comes from the payroll's To Date; the amount and the posting date
	(the last day of that month) come from that month's row on the employee's
	OTPL TDS document. Employees with no TDS record - or no amount for the month
	- are simply passed over, and a month already posted is left alone, so the
	button can be pressed again safely.
	"""
	doc = frappe.get_doc("OTPL Payroll", payroll) if isinstance(payroll, str) else payroll
	if doc.docstatus != 1:
		frappe.throw(_("Submit the payroll before posting TDS entries."))

	result = _post_tds_entries(doc)

	# Re-read the ledger into the payment requests: TDS debits the same payable
	# the salary entry credited, so anything already raised is now out of date.
	result["refreshed"] = _refresh_payable_requests(doc)

	if not result["created"] and not result["skipped"]:
		frappe.throw(_("No employee in this payroll has an OTPL TDS amount for {0} {1}.")
		             .format(result["month"], result["fiscal_year"]))
	return result


def _post_tds_entries(doc):
	"""Post this month's TDS vouchers for the payroll's employees.

	Returns quietly when nobody has a TDS amount, so the payroll submit can call
	it unconditionally; the button wraps this and complains instead.
	"""
	posting_date = getdate(doc.to_date)
	month = MONTHS[posting_date.month - 1]
	fiscal_year = _fiscal_year_for(posting_date)
	settings = frappe.get_doc("OTPL Accounting Settings", "OTPL Accounting Settings")

	created, skipped = [], []
	for row in doc.employees:
		tds_name = frappe.db.get_value(
			"OTPL TDS", {"employee": row.employee, "fiscal_year": fiscal_year}, "name")
		if not tds_name:
			continue

		tds_doc = frappe.get_doc("OTPL TDS", tds_name)
		detail = next((d for d in tds_doc.tds_details
		               if d.month == month and flt(d.amount) > 0), None)
		if not detail:
			continue
		if _je_is_live(detail.journal_entry):
			skipped.append(_("{0}: {1} already posted in {2}").format(
				row.employee, month, detail.journal_entry))
			continue

		jv = _build_tds_journal_entry(
			doc, tds_doc, row, detail, getdate(detail.posting_date or doc.to_date), settings)
		detail.db_set("otpl_payroll", doc.name, update_modified=False)
		detail.db_set("journal_entry", jv, update_modified=False)
		created.append({
			"employee": row.employee,
			"employee_name": row.employee_name,
			"amount": flt(detail.amount, 2),
			"journal_entry": jv,
		})

	return {"month": month, "fiscal_year": fiscal_year,
	        "created": created, "skipped": skipped}


def _refresh_payable_requests(doc):
	"""Re-read the ledger into this payroll's draft payment requests.

	Submitted requests are left alone: their payment entries are already out.
	"""
	refreshed = []
	for d in frappe.get_all("Salary Payable Request",
	                        {"otpl_payroll": doc.name, "docstatus": 0}, ["name"]):
		try:
			spr = frappe.get_doc("Salary Payable Request", d.name)
			spr.flags.ignore_permissions = True
			spr.refresh_from_ledger()
			refreshed.append(d.name)
		except Exception:
			frappe.log_error(
				title="OTPL Payroll {0}: could not refresh {1}".format(doc.name, d.name),
				message=frappe.get_traceback(),
			)
	return refreshed


def _build_tds_journal_entry(doc, tds_doc, row, detail, posting_date, settings):
	"""One standalone voucher: the employee's payable debited, TDS payable
	credited. Accounts come from Employee Salary Base Data exactly as Employee
	Salary picks them - the vertical's "TDS Due" row - and the cost center from
	the employee's sales order, falling back to their location.
	"""
	base = frappe.db.get_value(
		"Employee Salary Base Data",
		{"business_vertical": row.business_line, "purpose": TDS_PURPOSE},
		["dr_ledger", "cr_ledger", "employee_in_dr_or_cr_or_both"], as_dict=1,
	)
	if not base:
		frappe.throw(_("No '{0}' Employee Salary Base Data for {1} (employee {2}).").format(
			TDS_PURPOSE, row.business_line or _("(no business line)"), row.employee))

	cost_center = None
	if row.sales_order:
		cost_center = frappe.db.get_value("Cost Center", {"sales_order": row.sales_order}, "name")
	if not cost_center:
		cost_center = _location_cost_center(row.location, settings)

	amount = flt(detail.amount, 2)
	debit = {"account": base.dr_ledger, "debit_in_account_currency": amount,
	         "cost_center": cost_center}
	credit = {"account": base.cr_ledger, "credit_in_account_currency": amount,
	          "cost_center": cost_center}
	if base.employee_in_dr_or_cr_or_both in ("Dr", "Both"):
		debit["party_type"] = "Employee"
		debit["party"] = row.employee
	if base.employee_in_dr_or_cr_or_both in ("Cr", "Both"):
		credit["party_type"] = "Employee"
		credit["party"] = row.employee

	jv = frappe.new_doc("Journal Entry")
	jv.posting_date = posting_date
	jv.voucher_type = "Journal Entry"
	jv.company = frappe.db.get_value("Global Defaults", "Global Defaults", "default_company")
	jv.business_vertical = row.business_line
	jv.purpose = TDS_PURPOSE
	jv.user_remark = _("TDS for {0} - {1} ({2})").format(
		detail.month, row.employee_name or "", row.employee)
	jv.otpl_ref_doctype = tds_doc.doctype
	jv.otpl_ref_name = tds_doc.name
	jv.append("accounts", debit)
	jv.append("accounts", credit)
	jv.flags.ignore_mandatory = True
	jv.flags.ignore_permissions = True
	jv.insert()
	jv.submit()
	return jv.name


def _fiscal_year_for(posting_date):
	fy = frappe.db.sql(
		"""SELECT name FROM `tabFiscal Year`
		   WHERE %(d)s BETWEEN year_start_date AND year_end_date LIMIT 1""",
		{"d": posting_date},
	)
	if not fy:
		frappe.throw(_("No Fiscal Year covers {0}.").format(posting_date))
	return fy[0][0]


def _je_is_live(journal_entry):
	"""True while the voucher exists and is not cancelled."""
	if not journal_entry:
		return False
	docstatus = frappe.db.get_value("Journal Entry", journal_entry, "docstatus")
	return docstatus is not None and cint(docstatus) != 2


def _cancel_payroll_tds_entries(doc):
	"""TDS debits the same payable the salary entry credited, so the vouchers
	this payroll posted cannot outlive it. The rows are freed for a re-run."""
	rows = frappe.db.sql(
		"""SELECT name, journal_entry FROM `tabOTPL TDS Detail`
		   WHERE otpl_payroll = %s AND IFNULL(journal_entry, '') != ''""",
		doc.name, as_dict=True,
	)
	for row in rows:
		if _je_is_live(row.journal_entry):
			jv = frappe.get_doc("Journal Entry", row.journal_entry)
			jv.flags.ignore_permissions = True
			jv.ignore_linked_doctypes = ("GL Entry", "Stock Ledger Entry", "Payment Ledger Entry")
			jv.cancel()
		frappe.db.set_value("OTPL TDS Detail", row.name, "journal_entry", None,
		                    update_modified=False)


def _cancel_payroll_bookings(doc):
	"""Cancel every journal entry this payroll posted, and remove any payment
	request still sitting in draft against it."""
	for d in frappe.get_all("Salary Payable Request",
	                        {"otpl_payroll": doc.name, "docstatus": 0}, ["name"]):
		frappe.delete_doc("Salary Payable Request", d.name, force=1, ignore_permissions=True)

	for d in frappe.get_all("Journal Entry",
	                        {"otpl_ref_doctype": doc.doctype, "otpl_ref_name": doc.name,
	                         "docstatus": 1}, ["name"]):
		jv = frappe.get_doc("Journal Entry", d.name)
		jv.flags.ignore_permissions = True
		jv.ignore_linked_doctypes = ("GL Entry", "Stock Ledger Entry", "Payment Ledger Entry")
		jv.cancel()

	submitted = frappe.get_all("Salary Payable Request",
	                           {"otpl_payroll": doc.name, "docstatus": 1}, ["name"])
	if submitted:
		frappe.msgprint(
			_("These Salary Payable Requests were already submitted and were left "
			  "untouched; cancel them separately if the payments must be reversed: {0}")
			.format(", ".join(d.name for d in submitted))
		)
	doc.db_set("salary_entries_created", 0)



def _fetch_order_verticals(sales_orders):
	"""{sales_order: business_line} for the orders a payroll touches.

	An employee can work orders belonging to another vertical during the month
	(a USFD worker spending days on PAUT orders). The wages, the payable and the
	voucher itself all follow the vertical that owns the ORDER, so that
	vertical's P&L carries its own cost and no one else's.
	"""
	if not sales_orders:
		return {}
	rows = frappe.db.sql(
		"""SELECT name, business_line FROM `tabSales Order` WHERE name IN %(so)s""",
		{"so": tuple(sales_orders)}, as_dict=True,
	)
	return {r.name: r.business_line for r in rows if r.business_line}


def _location_cost_center(location, settings):
	"""Cost center for costs that belong to no sales order (office overhead).

	Only Noida and Haridwar have one; anything else returns None and ERPNext
	falls back to the company default at submit.
	"""
	if location == "Noida":
		return settings.get("noida_cost_center")
	if location == "Haridwar":
		return settings.get("haridwar_cost_center")
	return None


def _employee_order_parts(row, alloc_by_emp, default_so, fallback_used):
	"""[(sales_order, amount, cost_center)] for one employee, reconciled to the
	row's Total Salary Due."""
	due = flt(row.total_salary_due, 2)
	parts = [(so, amt, cc) for so, amt, _wd, cc in (alloc_by_emp.get(row.employee) or [])]
	if not parts:
		fallback = row.sales_order or default_so
		if not fallback:
			frappe.throw(
				_("Employee {0} has no sales order from attendance, no default on the "
				  "Employee master, and no Default Sales Order in OTPL Accounting "
				  "Settings.").format(row.employee)
			)
		if not row.sales_order:
			fallback_used.append("{0} -> {1}".format(row.employee, fallback))
		cc = frappe.db.get_value("Cost Center", {"sales_order": fallback}, "name")
		parts = [(fallback, due, cc)]

	# The allocation splits Total Salary Due exactly, but a hand-edit after
	# Calculate can leave a gap; push it onto the largest part.
	drift = flt(due - sum(p[1] for p in parts), 2)
	if drift:
		i = max(range(len(parts)), key=lambda k: abs(parts[k][1]))
		parts[i] = (parts[i][0], flt(parts[i][1] + drift, 2), parts[i][2])
	return parts


def _expense_vertical_for(sales_order, employee_vertical, order_vertical, default_so):
	"""Which vertical bears this slice of an employee's wages.

	The vertical that owns the SALES ORDER, because that is whose work was done.
	Two cases fall back to the employee's own vertical: an order with no business
	line of its own, and the settings-level catch-all order, which stands in for
	"no order at all" - an employee with no order is their own vertical's
	overhead, and charging them to whichever vertical that placeholder order
	happens to belong to would move real cost between P&Ls.
	"""
	if not sales_order or sales_order == default_so:
		return employee_vertical
	return order_vertical.get(sales_order) or employee_vertical


def _build_journal_entries(doc, by_vertical, alloc_by_emp, settings, default_so,
                           posting_date, fallback_used, order_vertical, base_data_by_vertical):
	"""One voucher per business vertical, internally consistent.

	Grouping is by the vertical that BEARS the cost, not the one the employee
	sits under, so a voucher tagged PAUT contains only PAUT's expense head, only
	PAUT's payable, and only PAUT's cost centers. An employee who worked orders
	across two verticals therefore appears on two vouchers - each carrying that
	vertical's share of their wages and, pro-rata, of their PF and ESIC.
	"""
	# vertical -> what that vertical's voucher owes
	expense = defaultdict(lambda: defaultdict(float))    # vertical -> (cc) -> amount
	credit = defaultdict(lambda: defaultdict(float))     # vertical -> employee -> amount
	pf_share = defaultdict(lambda: defaultdict(float))   # vertical -> employee -> pf
	esic_share = defaultdict(lambda: defaultdict(float))
	main_cc = defaultdict(dict)                          # vertical -> employee -> cost center
	order_rows = []
	employee_verticals = {}

	for employee_vertical, rows in by_vertical.items():
		for row in rows:
			parts = _employee_order_parts(row, alloc_by_emp, default_so, fallback_used)
			location_cc = _location_cost_center(row.location, settings)
			employee_verticals[row.employee] = employee_vertical

			# Split this employee's wages across the verticals that bear them.
			per_vertical = defaultdict(float)
			for sales_order, amount, cost_center in parts:
				cc = cost_center or location_cc
				vertical = _expense_vertical_for(
					sales_order, employee_vertical, order_vertical, default_so)
				if vertical not in base_data_by_vertical:
					vertical = employee_vertical
				expense[vertical][cc] += amount
				per_vertical[vertical] += amount
				main_cc[vertical].setdefault(row.employee, cc)
				order_rows.append((row.employee, sales_order, amount, cc, vertical))

			due = flt(row.total_salary_due, 2)
			for vertical, amount in per_vertical.items():
				credit[vertical][row.employee] += amount

			# PF and ESIC follow the wages that attracted them, so each voucher
			# carries the deduction belonging to the cost it booked.
			verticals = sorted(per_vertical, key=lambda v: (-per_vertical[v], v))
			ratios = [per_vertical[v] / due for v in verticals] if due else []
			for label, total, target in (("pf", flt(row.pf_employee_share, 2), pf_share),
			                             ("esic", flt(row.esic_employee_share, 2), esic_share)):
				if total <= 0 or not ratios:
					continue
				for vertical, part in zip(verticals, _split_amount(total, ratios)):
					if part:
						target[vertical][row.employee] += part

	created = []
	for vertical in sorted(set(expense) | set(credit)):
		name = _build_one_journal_entry(
			doc, vertical, base_data_by_vertical[vertical], expense[vertical],
			credit[vertical], pf_share[vertical], esic_share[vertical],
			main_cc[vertical], settings, posting_date)
		created.append(name)
		_stamp_order_allocations(
			doc, [r for r in order_rows if r[4] == vertical], name)
	return created


def _build_one_journal_entry(doc, vertical, base_data_name, expense_by_cc, credit_by_emp,
                             pf_by_emp, esic_by_emp, main_cc, settings, posting_date):
	base = frappe.db.get_value(
		"Employee Salary Base Data", base_data_name,
		["dr_ledger", "cr_ledger"], as_dict=1)
	expense_account = base.dr_ledger
	payable_account = base.cr_ledger

	is_haridwar = vertical == "ATW"
	statutory_cc = settings.get("haridwar_cost_center" if is_haridwar else "noida_cost_center")
	epf_expense = settings.get("epf_haridwar" if is_haridwar else "epf_noida")
	esic_expense = settings.get("esic_haridwar" if is_haridwar else "esic_noida")

	accounts = [
		{"account": expense_account, "debit_in_account_currency": flt(amount, 2), "cost_center": cc}
		for cc, amount in sorted(expense_by_cc.items(), key=lambda kv: str(kv[0]))
		if flt(amount, 2)
	]
	for employee, amount in sorted(credit_by_emp.items()):
		if not flt(amount, 2):
			continue
		accounts.append({
			"account": payable_account,
			"credit_in_account_currency": flt(amount, 2),
			"party_type": "Employee", "party": employee,
			"cost_center": main_cc.get(employee),
		})

	epf_total = esic_total = 0.0
	for employee, amount in sorted(pf_by_emp.items()):
		epf_total += flt(amount, 2)
		accounts.append({
			"account": payable_account, "debit_in_account_currency": flt(amount, 2),
			"party_type": "Employee", "party": employee, "cost_center": main_cc.get(employee),
		})
	for employee, amount in sorted(esic_by_emp.items()):
		esic_total += flt(amount, 2)
		accounts.append({
			"account": payable_account, "debit_in_account_currency": flt(amount, 2),
			"party_type": "Employee", "party": employee, "cost_center": main_cc.get(employee),
		})

	if epf_total > 0:
		employer = flt((epf_total / 12) * 13, 2)
		accounts.append({"account": epf_expense, "debit_in_account_currency": employer,
		                 "cost_center": statutory_cc})
		accounts.append({"account": settings.get("epf_payable"),
		                 "credit_in_account_currency": flt(epf_total + employer, 2),
		                 "cost_center": statutory_cc})
	if esic_total > 0:
		employer = flt((esic_total / 0.75) * 3.25, 2)
		accounts.append({"account": esic_expense, "debit_in_account_currency": employer,
		                 "cost_center": statutory_cc})
		accounts.append({"account": settings.get("esic_payable"),
		                 "credit_in_account_currency": flt(esic_total + employer, 2),
		                 "cost_center": statutory_cc})

	jv = frappe.new_doc("Journal Entry")
	jv.posting_date = posting_date
	jv.voucher_type = "Journal Entry"
	jv.company = frappe.db.get_value("Global Defaults", "Global Defaults", "default_company")
	jv.business_vertical = vertical
	# Salary Payable Request keys off this purpose when reading the salary back.
	jv.purpose = "Salary Due"
	jv.user_remark = _("Salary for {0} to {1} ({2}) - {3}").format(
		doc.from_date, doc.to_date, vertical, doc.name)
	jv.otpl_ref_doctype = doc.doctype
	jv.otpl_ref_name = doc.name
	for line in accounts:
		jv.append("accounts", line)
	jv.flags.ignore_mandatory = True
	jv.flags.ignore_permissions = True
	jv.insert()
	jv.submit()
	return jv.name


# -----------------------------------------------------------------------------
# Extra allowance (TADA + HRA + Conveyance + Telephone)
# -----------------------------------------------------------------------------
# Kept off the wage voucher on purpose. Extra allowance is not part of Total
# Salary Due - it is added back at Net Amount to Pay - so the "Salary Due"
# vouchers, which Salary Payable Request reads back off the ledger, must not
# carry it. It gets its own purpose and its own accounts: the bearing business
# line's Site Expense Account against that line's Payroll Payable.
EXTRA_ALLOWANCE_PURPOSE = "Salary Due Extra Allowance"


def _extra_allowance_shares(doc):
	"""employee -> [(sales_order, ratio, cost_center), ...] for splitting allowances.

	The allocation's money columns cannot be reused here: they apportion Total
	Salary Due, and an employee whose salary nets to nothing this month still
	earned their TADA and HRA. So the split falls back on the days the
	allocation was itself built from - which is what "worked in two business
	lines" means - and the ratios are recomputed over those days.
	"""
	shares = defaultdict(list)
	for a in doc.get("order_allocations") or []:
		if not a.sales_order:
			continue
		weight = flt(a.worked_days) or flt(a.allocated_days) or flt(a.allocation_ratio)
		shares[a.employee].append((a.sales_order, weight, a.cost_center))

	out = {}
	for employee, parts in shares.items():
		total = sum(w for _so, w, _cc in parts)
		if total > 0:
			out[employee] = [(so, w / total, cc) for so, w, cc in parts]
		else:
			# Allocated on an employee-default order with no day tally behind
			# it: spread evenly rather than dropping the allowance.
			even = 1.0 / len(parts)
			out[employee] = [(so, even, cc) for so, _w, cc in parts]
	return out


def _extra_allowance_parts(row, shares, settings, default_so, fallback_used):
	"""[(sales_order, amount, cost_center)] splitting one row's extra allowance."""
	extra = flt(getattr(row, "extra_allowance", 0) or 0, 2)
	parts = shares.get(row.employee)
	if not parts:
		fallback = row.sales_order or default_so
		if not fallback:
			frappe.throw(
				_("Employee {0} has extra allowance but no sales order from attendance, "
				  "no default on the Employee master, and no Default Sales Order in "
				  "OTPL Accounting Settings.").format(row.employee)
			)
		if not row.sales_order:
			note = "{0} -> {1}".format(row.employee, fallback)
			# The wage pass may already have reported this employee; only rows
			# it skipped (nothing due) need adding.
			if note not in fallback_used:
				fallback_used.append(note)
		cc = frappe.db.get_value("Cost Center", {"sales_order": fallback}, "name")
		parts = [(fallback, 1.0, cc)]

	location_cc = _location_cost_center(row.location, settings)
	amounts = _split_amount(extra, [r for _so, r, _cc in parts])
	return [
		(so, amounts[i], cc or location_cc)
		for i, (so, _r, cc) in enumerate(parts)
	]


def _collect_extra_allowance_parts(doc, settings, default_so, fallback_used):
	"""employee -> (business_line, location, [(sales_order, amount, cost_center), ...]).

	Every row with an allowance is collected, including those the wage pass
	skipped for having nothing due - the allowance is earned either way.
	"""
	shares = _extra_allowance_shares(doc)
	out, skipped = {}, []
	for row in doc.employees:
		if flt(getattr(row, "extra_allowance", 0) or 0, 2) <= 0:
			continue
		if not row.business_line:
			skipped.append("{0} (no business line)".format(row.employee))
			continue
		out[row.employee] = (
			row.business_line,
			row.location,
			_extra_allowance_parts(row, shares, settings, default_so, fallback_used),
		)
	return out, skipped


def _preflight_extra_allowance_accounts(verticals):
	"""Resolve the Site Expense / Payroll Payable pair for every vertical about
	to bear extra allowance.

	All-or-nothing, exactly as the wage booking is: report every misconfigured
	business line together so the whole thing is fixable in one pass, rather
	than posting half the verticals and failing on the rest.
	"""
	resolved, problems = {}, []
	for vertical in verticals:
		acc = frappe.db.get_value(
			"Business Line", vertical,
			["site_expense_account", "payroll_payable"], as_dict=1,
		) or frappe._dict()
		if not acc.get("site_expense_account"):
			problems.append(
				_("Business Line {0} has no Site Expense Account set.").format(vertical))
		if not acc.get("payroll_payable"):
			problems.append(
				_("Business Line {0} has no Payroll Payable account set.").format(vertical))
		if acc.get("site_expense_account") and acc.get("payroll_payable"):
			resolved[vertical] = acc
	if problems:
		frappe.throw(
			_("Cannot book extra allowance until these are configured:")
			+ "<br><br>" + "<br>".join("\u2022 " + p for p in problems),
			title=_("Extra Allowance Accounts Not Configured"),
		)
	return resolved


def _build_extra_allowance_entries(doc, extra_parts, order_vertical, default_so,
                                   posting_date, accounts_by_vertical):
	"""One extra-allowance voucher per business line that bears the cost.

	Same shape as the wage voucher - Site Expense debited per cost center,
	Payroll Payable credited per employee - and grouped the same way, by the
	vertical that owns the SALES ORDER. An employee who worked two lines
	therefore has their allowance divided between two vouchers, each debiting
	its own line's Site Expense Account.
	"""
	expense = defaultdict(lambda: defaultdict(float))   # vertical -> cost center -> amount
	credit = defaultdict(lambda: defaultdict(float))    # vertical -> employee -> amount
	main_cc = defaultdict(dict)                         # vertical -> employee -> cost center

	for employee, (employee_vertical, _location, parts) in sorted(extra_parts.items()):
		for sales_order, amount, cost_center in parts:
			if not flt(amount, 2):
				continue
			vertical = _expense_vertical_for(
				sales_order, employee_vertical, order_vertical, default_so)
			expense[vertical][cost_center] += flt(amount, 2)
			credit[vertical][employee] += flt(amount, 2)
			main_cc[vertical].setdefault(employee, cost_center)

	verticals = sorted(set(expense) | set(credit))
	if not verticals:
		return []

	company = frappe.db.get_value("Global Defaults", "Global Defaults", "default_company")
	created = []
	for vertical in verticals:
		acc = accounts_by_vertical[vertical]
		accounts = [
			{"account": acc.site_expense_account,
			 "debit_in_account_currency": flt(amount, 2), "cost_center": cc}
			for cc, amount in sorted(expense[vertical].items(), key=lambda kv: str(kv[0]))
			if flt(amount, 2)
		]
		for employee, amount in sorted(credit[vertical].items()):
			if not flt(amount, 2):
				continue
			accounts.append({
				"account": acc.payroll_payable,
				"credit_in_account_currency": flt(amount, 2),
				"party_type": "Employee", "party": employee,
				"cost_center": main_cc[vertical].get(employee),
			})
		if not accounts:
			continue

		jv = frappe.new_doc("Journal Entry")
		jv.posting_date = posting_date
		jv.voucher_type = "Journal Entry"
		jv.company = company
		jv.business_vertical = vertical
		# Deliberately not 'Salary Due': Salary Payable Request matches that
		# purpose exactly when reading the month's salary back off the ledger,
		# and the allowance must not be counted there as wages.
		jv.purpose = EXTRA_ALLOWANCE_PURPOSE
		jv.user_remark = _("Extra allowance for {0} to {1} ({2}) - {3}").format(
			doc.from_date, doc.to_date, vertical, doc.name)
		jv.otpl_ref_doctype = doc.doctype
		jv.otpl_ref_name = doc.name
		for line in accounts:
			jv.append("accounts", line)
		jv.flags.ignore_mandatory = True
		jv.flags.ignore_permissions = True
		jv.insert()
		jv.submit()
		created.append(jv.name)
	return created


def _stamp_order_allocations(doc, order_rows, jv_name):
	"""Write the voucher and the cost centre actually used back onto the order
	allocation rows, so the payroll shows where each order's salary was booked."""
	index = {}
	for a in doc.get("order_allocations") or []:
		index.setdefault((a.employee, a.sales_order), a)
	for employee, sales_order, _amount, cost_center, _vertical in order_rows:
		alloc = index.get((employee, sales_order))
		if not alloc:
			continue
		alloc.db_set("journal_entry", jv_name, update_modified=False)
		if cost_center and alloc.cost_center != cost_center:
			alloc.db_set("cost_center", cost_center, update_modified=False)


def _create_salary_payable_requests(doc, verticals, posting_date):
	"""Raise a draft Salary Payable Request per vertical.

	Best effort: the journal entries are the point of this run, so a payment
	request that cannot be built (missing base data, say) is reported rather
	than allowed to roll the whole posting back.
	"""
	made = []
	# A vertical that already has a live request (a retry after a partial
	# failure) is not raised a second time.
	existing = {
		d.business_vertical for d in frappe.get_all(
			"Salary Payable Request",
			{"otpl_payroll": doc.name, "docstatus": ["<", 2]}, ["business_vertical"])
	}
	try:
		for vertical in verticals:
			if vertical in existing:
				continue
			spr = frappe.new_doc("Salary Payable Request")
			spr.business_vertical = vertical
			# Must match the journal entries' posting date: get_from_jv reads the
			# salary back by exact posting_date.
			spr.date_till_salary_to_calculate = posting_date
			spr.otpl_payroll = doc.name
			# Every employee the payroll covered should appear, including those
			# with nothing to pay this month; filtering by payout was dropping
			# people the payroll had booked.
			spr.due_greater_then_zero = 0
			spr.flags.ignore_permissions = True
			spr.populate_details()
			if not spr.get("salary_payable_request_details"):
				continue
			spr.insert()
			made.append(spr.name)
		return made, None
	except Exception:
		frappe.log_error(
			title="OTPL Payroll {0}: Salary Payable Request failed".format(doc.name),
			message=frappe.get_traceback(),
		)
		return made, _("see Error Log")


def _request_coverage_gaps(doc, posting_date):
	"""Employees the payroll booked who are in none of its payment requests.

	A request with no rows is never saved, and a request leaves out anyone
	already on another submitted request for the same date (the double-payment
	guard in Salary Payable Request.get_exclude_employee). Both are correct,
	but silent: in Oct 2026 a whole vertical's request came out empty and its
	employee went unpaid until the salary check found it.
	"""
	booked = {
		r.employee: r.business_line for r in doc.employees
		if r.employee and r.business_line and (
			flt(r.total_salary_due, 2) > 0
			or flt(getattr(r, "extra_allowance", 0) or 0, 2) > 0)
	}
	if booked:
		# Employees joining after the period are left off the requests on purpose.
		for r in frappe.db.sql(
				"SELECT name FROM `tabEmployee` WHERE name IN %s AND date_of_joining > %s",
				(tuple(booked), getdate(doc.to_date))):
			booked.pop(r[0], None)
	if not booked:
		return []

	covered = {
		r[0] for r in frappe.db.sql(
			"""SELECT d.employee
			   FROM `tabSalary Payable Request Details` d
			   INNER JOIN `tabSalary Payable Request` p ON p.name = d.parent
			   WHERE p.otpl_payroll = %s AND p.docstatus < 2""",
			doc.name)
	}
	missing = sorted(set(booked) - covered)
	# The request raised for each vertical, so a row taken off one by hand
	# (Oct 2026: three employees removed from SPR00062 / SPR00067) is named
	# as such rather than reported as "no request raised".
	request_for = {}
	for r in frappe.get_all("Salary Payable Request",
	                        {"otpl_payroll": doc.name, "docstatus": ["<", 2]},
	                        ["name", "business_vertical"]):
		request_for.setdefault(r.business_vertical, []).append(r.name)
	if not missing:
		return []

	elsewhere = {}
	for r in frappe.db.sql(
			"""SELECT d.employee, p.name
			   FROM `tabSalary Payable Request Details` d
			   INNER JOIN `tabSalary Payable Request` p ON p.name = d.parent
			   WHERE p.docstatus = 1 AND p.date_till_salary_to_calculate = %s
			     AND IFNULL(p.otpl_payroll, '') != %s AND d.employee IN %s""",
			(posting_date, doc.name, tuple(missing))):
		elsewhere.setdefault(r[0], []).append(r[1])

	lines = []
	for emp in missing:
		if emp in elsewhere:
			reason = _("already on submitted request {0}").format(", ".join(elsewhere[emp]))
		elif booked[emp] in request_for:
			reason = _("not on {0}, the request for {1}: removed from it?").format(
				", ".join(request_for[booked[emp]]), booked[emp])
		else:
			reason = _("no request raised for {0}").format(booked[emp])
		lines.append("{0} ({1})".format(emp, reason))
	return [_("Booked but in no Salary Payable Request of this payroll - pay or "
	          "confirm by hand: {0}").format(", ".join(lines))]


def _unposted_tds_warning(doc):
	"""TDS the payroll deducted in its own figures but nobody has posted yet.

	TDS posting stays manual by the client's rule (Process TDS Entry, or a
	voucher keyed by hand), so this only reports. Until it is posted the
	payment requests, which read the ledger, pay the TDS out to the employee.
	"""
	with_tds = ["{0} ({1})".format(r.employee, flt(r.tds, 2))
	            for r in doc.employees if r.employee and flt(r.tds, 2) > 0]
	if not with_tds:
		return []
	return [_("TDS is deducted on this payroll but not posted yet: {0}. Run Process "
	          "TDS Entry (or post it by hand), then Refresh from Ledger on the requests, "
	          "before paying.").format(", ".join(with_tds))]


def _zero_gross_warning(doc):
	"""Rows with no gross salary and no days worked: nothing is booked for them,
	so they are only reported - likely test or old records.

	Zero gross WITH days worked never gets here: validate_rows_bookable refuses
	the submit for those.
	"""
	idle = [r.employee for r in doc.employees
	        if r.employee and flt(r.gross_salary) <= 0 and flt(r.days_worked) <= 0
	        and flt(getattr(r, "extra_allowance", 0) or 0, 2) <= 0]
	if not idle:
		return []
	return [_("Zero gross and no attendance (test or old record? mark inactive): "
	          "{0}").format(", ".join(idle))]


@frappe.whitelist()
def retry_salary_payable_requests(payroll):
	"""Raise the payment requests a booked payroll is missing.

	Request creation is best effort on submit, and Retry Salary Entry refuses a
	payroll that is already booked, so without this a failure there could only
	be worked around with a hand-made request - which is not scoped to the
	payroll and reads only the employee's own vertical.
	"""
	doc = frappe.get_doc("OTPL Payroll", payroll)
	if doc.docstatus != 1 or not doc.get("salary_entries_created"):
		frappe.throw(_("Book this payroll's salary entries first."))
	verticals = sorted({
		r.business_line for r in doc.employees
		if r.business_line and (flt(r.total_salary_due, 2) > 0
		                        or flt(getattr(r, "extra_allowance", 0) or 0, 2) > 0)
	})
	made, error = _create_salary_payable_requests(doc, verticals, getdate(doc.to_date))
	if error:
		frappe.throw(_("Salary Payable Request not created: {0}").format(error))
	return made


# -----------------------------------------------------------------------------
# Salary sheet download
# -----------------------------------------------------------------------------
_SKIP_FIELDTYPES = ("Section Break", "Column Break", "Tab Break", "HTML", "Button")


def _sheet_columns(doctype):
	"""(fieldname, label) for every real column of a child doctype, in the
	order the form shows them, so the export tracks the doctype definition."""
	return [
		(f.fieldname, f.label or f.fieldname)
		for f in frappe.get_meta(doctype).fields
		if f.fieldtype not in _SKIP_FIELDTYPES
	]


def _write_sheet(ws, columns, rows, numeric_from=None):
	from openpyxl.styles import Font, PatternFill
	from openpyxl.utils import get_column_letter

	header_fill = PatternFill("solid", fgColor="D9E1F2")
	bold = Font(bold=True)

	for c_idx, (_fn, label) in enumerate(columns, 1):
		cell = ws.cell(row=1, column=c_idx, value=label)
		cell.font = bold
		cell.fill = header_fill
	ws.freeze_panes = "A2"

	for r_idx, row in enumerate(rows, 2):
		for c_idx, (fn, _label) in enumerate(columns, 1):
			value = row.get(fn)
			if isinstance(value, Decimal):
				value = float(value)
			ws.cell(row=r_idx, column=c_idx, value=value)

	# Totals for the numeric columns, so the sheet foots.
	if rows and numeric_from:
		total_row = len(rows) + 2
		ws.cell(row=total_row, column=1, value="TOTAL").font = bold
		for c_idx, (fn, _label) in enumerate(columns, 1):
			if fn in numeric_from:
				col = get_column_letter(c_idx)
				cell = ws.cell(row=total_row, column=c_idx,
				               value="=SUM({0}2:{0}{1})".format(col, total_row - 1))
				cell.font = bold

	for c_idx, (_fn, label) in enumerate(columns, 1):
		width = max(10, min(32, len(str(label)) + 4))
		ws.column_dimensions[get_column_letter(c_idx)].width = width


@frappe.whitelist()
def download_salary_sheet(payroll):
	"""Emit the salary register as a two-sheet workbook: the per-employee
	sheet, and the sales-order wise split behind it."""
	from openpyxl import Workbook
	from io import BytesIO

	doc = frappe.get_doc("OTPL Payroll", payroll)
	doc.check_permission("read")

	wb = Workbook()

	detail_cols = _sheet_columns("OTPL Payroll Detail")
	numeric = {
		fn for fn, _l in detail_cols
		if frappe.get_meta("OTPL Payroll Detail").get_field(fn).fieldtype
		in ("Currency", "Float", "Int", "Percent")
	}
	ws = wb.active
	ws.title = "Salary Sheet"
	_write_sheet(ws, detail_cols, [r.as_dict() for r in doc.employees], numeric)

	alloc_cols = _sheet_columns("OTPL Payroll Order Allocation")
	alloc_numeric = {"worked_days", "allocated_days", "salary_amount", "total_salary_due"}
	ws2 = wb.create_sheet("Order Wise")
	_write_sheet(ws2, alloc_cols,
	             [r.as_dict() for r in (doc.get("order_allocations") or [])],
	             alloc_numeric)

	out = BytesIO()
	wb.save(out)

	frappe.response["type"] = "binary"
	frappe.response["filecontent"] = out.getvalue()
	frappe.response["filename"] = "Salary Sheet {0} {1} to {2}.xlsx".format(
		doc.name, doc.from_date, doc.to_date)
