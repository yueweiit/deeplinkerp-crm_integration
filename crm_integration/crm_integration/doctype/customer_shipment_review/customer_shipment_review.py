from frappe.model.document import Document


class CustomerShipmentReview(Document):
	"""Audited financial approval of one sales order in one delivery note."""

	def validate(self):
		from crm_integration.crm_integration.shipment_statement import check_service_write

		check_service_write(self)

	on_trash = validate
