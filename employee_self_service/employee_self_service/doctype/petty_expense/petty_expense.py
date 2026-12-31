# Copyright (c) 2023, Nesscale Solutions Private Limited and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe import _


class PettyExpense(Document):
    def validate(self):
        self.validate_account()

    def validate_account(self):
        default_mode_of_payment_account = frappe.db.get_value(
            "Mode of Payment Account",
            {"parent": self.mode_of_payment, "company": self.company},
            "default_account",
        )
        if not default_mode_of_payment_account:
            frappe.throw(
                _(
                    "Default account not set for mode of payment {0}".format(
                        self.mode_of_payment
                    )
                )
            )
        self.payment_account = default_mode_of_payment_account

    def on_submit(self):
        self.make_journal_entry()

    def on_cancel(self):
        # The journal cannot be cancelled first (this form links to it), so the
        # old "cancel the journal first" rule made both uncancellable: cancel it here.
        if self.journal_entry and frappe.db.get_value(
            "Journal Entry", self.journal_entry, "docstatus"
        ) == 1:
            jv_doc = frappe.get_doc("Journal Entry", self.journal_entry)
            jv_doc.flags.ignore_links = True
            jv_doc.flags.ignore_permissions = True
            jv_doc.cancel()

    def make_journal_entry(self):
        jv_doc = frappe.new_doc("Journal Entry")
        jv_doc.entry_type = "Journal Entry"
        jv_doc.company = self.company
        jv_doc.posting_date = self.date
        jv_doc.user_remark = self.description
        if jv_doc.meta.has_field("otpl_ref_doctype"):
            # link back to the form, as on every other OTPL-generated journal
            jv_doc.otpl_ref_doctype = self.doctype
            jv_doc.otpl_ref_name = self.name
        jv_doc.append(
            "accounts",
            dict(
                account=self.expense_account,
                debit_in_account_currency=self.amount,
                cost_center=self.cost_center,
            ),
        )
        jv_doc.append(
            "accounts",
            dict(
                account=self.payment_account,
                credit_in_account_currency=self.amount,
                cost_center=self.cost_center,
            ),
        )
        # submit() of a new document returns None in v12: keep jv_doc
        jv_doc.submit()
        self.journal_entry = jv_doc.name
        # update_modified=False: the open form can still be cancelled without a reload
        frappe.db.set_value(self.doctype, self.name, "journal_entry", jv_doc.name, update_modified=False)
