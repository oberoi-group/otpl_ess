// Copyright (c) 2026, Nesscale Solutions Private Limited and contributors
// For license information, please see license.txt

frappe.ui.form.on('OTPL AL Ledger Entry', {
	refresh: function(frm) {
		frm.disable_save();
	}
});
