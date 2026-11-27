// Copyright (c) 2021, Frappe and contributors
// For license information, please see LICENSE

frappe.ui.form.on("Ecommerce Integration Log", {
	refresh: function (frm) {
		const bulk_method = "ecommerce_core.product_import.runner.retry_bulk_sync_job";
		const retriable =
			frm.doc.status == "Error" ||
			(["Failed", "Partial Success"].includes(frm.doc.status) &&
				frm.doc.method == bulk_method);
		if (frm.doc.request_data && retriable) {
			frm.add_custom_button(__("Retry"), function () {
				frappe.call({
					method: "ecommerce_core.ecommerce_core.doctype.ecommerce_integration_log.ecommerce_integration_log.resync",
					args: {
						method: frm.doc.method,
						name: frm.doc.name,
						request_data: frm.doc.request_data,
					},
					callback: function (r) {
						frappe.msgprint(__("Reattempting to sync"));
					},
				});
			}).addClass("btn-primary");
		}
	},
});
