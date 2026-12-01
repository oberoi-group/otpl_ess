# -*- coding: utf-8 -*-
# Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt

from __future__ import unicode_literals
from frappe.model.document import Document


class OTPLALLedgerEntry(Document):
	"""One movement of an employee's Annual Leave (AL) balance.

	Written only by code (OTPL Payroll submit / cancel and the opening-balance
	patch), never by hand: ``balance_after`` is the running balance, so an
	entry typed in out of order would corrupt every later row. The live balance
	itself stays on OTPL Employee Leave Balance; these rows are its history."""
	pass
