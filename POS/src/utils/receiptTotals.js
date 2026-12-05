/**
 * The numbers a receipt prints, worked out the same way for every printer
 * (ESC/POS for USB/Bluetooth in bluetoothPrinter.js, the HTML window in
 * printInvoice.js) and for both data sources: the cart's print data right
 * after payment, and an invoice fetched back from ERP.
 *
 * Totals read like the cashier's payment screen:
 *   Subtotal      — items before any discount
 *   Diskon Item   — every item's own discount, summed
 *   Diskon Faktur — the transaction discount, with the round-to-100
 *                   "Pembulatan" folded in, the way ERP stores it
 *   Grand Total
 * Matches the desktop app (pos-desktop main/printer.js) and the ERP print
 * format "58 TEST".
 */

/**
 * Per-line figures. Each item's gross is qty x price_list_rate and its
 * discount is gross minus what the line actually costs:
 *  - from ERP, `amount` is the line's net (discount_amount is per unit there);
 *  - in the cart's print data there is no `amount`, and discount_amount is
 *    already the line's total.
 * A promo's free item (buy X get Y) is priced at 0 and printed as GRATIS —
 * its discount_amount is just what it would have cost.
 */
export function receiptItems(inv) {
	return (inv.items || []).map((item) => {
		const qty = Number(item.qty ?? item.quantity ?? 0)
		const name = item.item_name || item.item_code || ""
		if (item.is_free_item) {
			return { name, qty, free: true, rate: 0, gross: 0, discount: 0, serial_no: item.serial_no }
		}
		let rate = Number(item.price_list_rate) || Number(item.rate) || 0
		let gross = Math.trunc(qty * rate)
		const net =
			item.amount !== undefined && item.amount !== null
				? Number(item.amount)
				: gross - (Number(item.discount_amount) > 0 ? Number(item.discount_amount) : 0)
		// A Pricing Rule margin makes the charged price higher than the list
		// price on an ERP doc; print the charged price, with no discount.
		if (net > gross) {
			rate = Number(item.rate) || (qty ? net / qty : 0)
			gross = Math.trunc(net)
		}
		return { name, qty, free: false, rate, gross, discount: Math.max(0, Math.round(gross - net)), serial_no: item.serial_no }
	})
}

export function receiptTotals(inv) {
	const items = receiptItems(inv)
	const subtotal = items.reduce((s, i) => s + i.gross, 0)
	const itemDiscount = items.reduce((s, i) => s + i.discount, 0)

	const showInclusive = inv.flags?.show_inclusive_tax_in_print || inv.show_inclusive_tax_in_print
	const taxes = []
	let extraTax = 0
	for (const t of inv.taxes || []) {
		if (t.included_in_print_rate && !showInclusive) continue
		const desc = t.description || "Pajak"
		taxes.push({ label: desc.includes("%") ? desc : `${desc}@${t.rate}%`, amount: Number(t.tax_amount) || 0 })
		if (!t.included_in_print_rate) extraTax += Number(t.tax_amount) || 0
	}

	// The cart's print data has the discount before rounding and the grand
	// total after it; a doc from ERP has the rounding folded in already (gap
	// 0). Rounding is always under 100 — a bigger gap is something else and is
	// left alone. Points redeemed don't lower grand_total (paid like a payment).
	const discount = Number(inv.discount_amount) || 0
	const grandTotal = Number(inv.grand_total) || 0
	const rounding = Math.round(grandTotal - (subtotal - itemDiscount + extraTax - discount))
	const invoiceDiscount = Math.abs(rounding) < 100 ? discount - rounding : discount

	return {
		items,
		subtotal,
		itemDiscount,
		taxes,
		invoiceDiscount,
		loyalty: Number(inv.loyalty_amount) || 0,
		grandTotal,
	}
}
