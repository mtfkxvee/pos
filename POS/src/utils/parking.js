/**
 * Parking items, their card numbers, and the "BUKTI BAYAR PARKIR" slip.
 *
 * A sale with a parking item also prints a parking slip the customer hands
 * to the parking attendant on the way out. It is always its own print job
 * (the auto-cutter cuts each job cleanly), and a sale of nothing but parking
 * prints only the slip. Returns never get one.
 *
 * Same layout as the desktop app's slip (pos-desktop main/printer.js).
 */
import { getCachedCompanyAddress } from "@/utils/offline/cache"

// The only parking items in ERP (checked against the live Item list; other
// "park" matches are unrelated stock). Matched by code, not name.
export const PARKING_ITEM_CODES = new Set([
	"STO-ITEM-2026-00294", // PARKIR MOTOR
	"STO-ITEM-2026-00295", // PARKIR MOBIL
])

export function isParkingItem(item) {
	return PARKING_ITEM_CODES.has(item?.item_code)
}

/**
 * The cashier's parking card number travels to ERP in the invoice item's
 * description, as "No. Kartu: <no>" — Sales Invoice Item has no field of its
 * own for it, and this way a reprint fetched from ERP still has it.
 */
export function parkingCardDescription(cardNo) {
	const card = String(cardNo || "").trim()
	return card ? `No. Kartu: ${card}` : ""
}

function parkingCardNo(item) {
	if (item.parking_card_no) return String(item.parking_card_no).trim()
	// Description is a Text Editor field, so strip tags first.
	const text = String(item.description || "").replace(/<[^>]*>/g, " ")
	const m = /No\. Kartu:\s*([^\n]+?)\s*$/m.exec(text)
	return m ? m[1].trim() : ""
}

export function getParkingItems(inv) {
	if (!inv || inv.is_return) return []
	return (inv.items || []).filter(isParkingItem)
}

export function isOnlyParking(inv) {
	const parking = getParkingItems(inv)
	return parking.length > 0 && parking.length === (inv.items || []).length
}

// ── Slip content (shared by the ESC/POS and HTML renderings) ─────────────────

function _num(val) {
	const v = Math.floor(val || 0)
	const s = Math.abs(v).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ".")
	return (v < 0 ? "-" : "") + s
}

function _slipContent(inv) {
	const pad = (n) => String(n).padStart(2, "0")
	let date = ""
	let time = String(inv.posting_time || "").substring(0, 5)
	const ymd = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(inv.posting_date || ""))
	if (ymd) date = `${ymd[3]}/${ymd[2]}/${ymd[1]}`
	// Offline invoices are named OFFLINE-<timestamp>-...; that is their time.
	const offlineTs = /^OFFLINE-(\d+)/.exec(inv.name || "")
	if (offlineTs || !date) {
		const d = offlineTs ? new Date(Number(offlineTs[1])) : new Date()
		date = `${pad(d.getDate())}/${pad(d.getMonth() + 1)}/${d.getFullYear()}`
		time = `${pad(d.getHours())}:${pad(d.getMinutes())}`
	}

	const parkingItems = getParkingItems(inv)
	const onlyParking = isOnlyParking(inv)
	let total = 0
	const lines = parkingItems.map((item) => {
		const qty = item.qty ?? item.quantity ?? 0
		const rate = item.price_list_rate || item.rate || 0
		const amount = Math.trunc(qty * rate) - (item.discount_amount > 0 ? item.discount_amount : 0)
		total += amount
		return { name: item.item_name || item.item_code, qty, rate, amount }
	})

	const payments = (inv.payments || []).filter((p) => Number(p.amount))
	// Only parking: the slip is the sole print, so it shows what was paid and
	// the change. Mixed sale: the receipt shows those; the slip just the mode.
	const paymentRows = onlyParking
		? [
				...payments.map((p) => [p.mode_of_payment, _num(p.amount)]),
				...(inv.change_amount > 0 ? [["Kembali", _num(inv.change_amount)]] : []),
			]
		: payments.length
			? [[[...new Set(payments.map((p) => p.mode_of_payment))].join("/"), _num(total)]]
			: []

	let addr = null
	try {
		addr = getCachedCompanyAddress()
	} catch {
		/* no cached address */
	}

	return {
		title: addr?.address_title || inv.company || "",
		subtitle: addr?.address_line1 || "",
		nota: inv.name || "",
		date: `${date} ${time}`.trim(),
		kasir: String(inv.owner || "").split("@")[0],
		cards: [...new Set(parkingItems.map(parkingCardNo).filter(Boolean))],
		lines,
		total,
		paymentRows,
	}
}

// ── ESC/POS (USB / Bluetooth) ────────────────────────────────────────────────

export function buildParkingSlipData(inv, cols = 32, openCashDrawer = false) {
	const c = _slipContent(inv)
	const enc = new TextEncoder()
	const b = []
	const push = (...bytes) => b.push(...bytes)
	const line = (str = "") => b.push(...enc.encode(String(str).substring(0, cols) + "\n"))
	const sep = () => line("-".repeat(cols))
	const row = (label, value) => {
		const l = String(label).substring(0, cols - value.length - 1)
		return l + " ".repeat(Math.max(1, cols - l.length - value.length)) + value
	}
	const bold = (on) => push(0x1b, 0x45, on ? 1 : 0)
	const align = (a) => push(0x1b, 0x61, a) // 0 left, 1 center

	push(0x1b, 0x40) // init
	if (openCashDrawer) push(0x1b, 0x70, 0x00, 0x19, 0xfa)

	align(1)
	bold(true)
	line(c.title)
	bold(false)
	if (c.subtitle) line(c.subtitle)
	sep()
	bold(true)
	line("BUKTI BAYAR PARKIR")
	bold(false)
	sep()

	align(0)
	line(`No. Nota : ${c.nota}`)
	line(`Tanggal  : ${c.date}`)
	line(`Kasir    : ${c.kasir}`)
	sep()

	// Card number printed huge (3x) so the attendant can read it at a glance.
	if (c.cards.length) {
		align(1)
		line("No. Kartu")
		bold(true)
		push(0x1d, 0x21, 0x22) // 3x width, 3x height
		for (const card of c.cards) b.push(...enc.encode(card + "\n"))
		push(0x1d, 0x21, 0x00)
		bold(false)
		align(0)
		sep()
	}

	for (const l of c.lines) {
		bold(true)
		line(row(l.name, _num(l.amount)))
		bold(false)
		line(`${l.qty} x ${_num(l.rate)}`)
	}
	sep()

	bold(true)
	line(row("TOTAL", `Rp${_num(c.total)}`))
	bold(false)
	for (const [label, value] of c.paymentRows) line(row(label, value))
	sep()

	align(1)
	bold(true)
	line("Serahkan nota ini ke petugas")
	line("parkir saat keluar")
	bold(false)
	line("Berlaku 1 kali, hari ini saja")
	line("Terima kasih")
	align(0)

	push(0x1b, 0x64, 0x04) // feed
	push(0x1d, 0x56, 0x00) // cut
	return new Uint8Array(b)
}

// ── Browser print window ─────────────────────────────────────────────────────

function _esc(s) {
	return String(s ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch])
}

/** Opens the parking slip in its own window and prints it (its own print job). */
export function printParkingSlipWindow(inv, paperSize = "58mm") {
	const c = _slipContent(inv)
	const is80mm = String(paperSize).includes("80")
	const paperWidth = is80mm ? "80mm" : "58mm"
	const row = (label, value, style = "") =>
		`<p style="${style}">${_esc(label)}<span style="float:right;">${_esc(value)}</span></p>`

	const html = `<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<title>Parkir ${_esc(c.nota)}</title>
<style>
	@page { size: ${paperWidth} auto; margin: 0; }
	* { box-sizing: border-box; }
	body {
		font-family: 'Courier New', 'Courier', monospace;
		width: ${paperWidth}; max-width: ${paperWidth};
		margin: 0; padding: ${is80mm ? "2px 20px" : "2px 5px"};
		font-size: 12px; line-height: 1.4; background: #fff; font-weight: bold;
	}
	p { margin: 0; padding: 0; }
	hr { border: none; border-top: 1px dashed #333; margin: 2px 0; }
	.tc { text-align: center; }
	.card { font-size: ${is80mm ? "40px" : "32px"}; line-height: 1.15; word-break: break-all; }
	@media print { .no-print { display: none; } }
</style>
</head>
<body>
<p class="tc" style="font-size:13px;">${_esc(c.title)}</p>
${c.subtitle ? `<p class="tc" style="font-size:9px;">${_esc(c.subtitle)}</p>` : ""}
<hr>
<p class="tc" style="font-size:13px;">BUKTI BAYAR PARKIR</p>
<hr>
<p>No. Nota : ${_esc(c.nota)}</p>
<p>Tanggal  : ${_esc(c.date)}</p>
<p>Kasir    : ${_esc(c.kasir)}</p>
<hr>
${c.cards.length ? `<p class="tc">No. Kartu</p>
${c.cards.map((card) => `<p class="tc card">${_esc(card)}</p>`).join("\n")}
<hr>` : ""}
${c.lines.map((l) => `${row(l.name, _num(l.amount))}<p style="font-weight:normal;">${_esc(l.qty)} x ${_num(l.rate)}</p>`).join("\n")}
<hr>
${row("TOTAL", `Rp${_num(c.total)}`, "font-size:13px;")}
${c.paymentRows.map(([label, value]) => row(label, value, "font-weight:normal;")).join("\n")}
<hr>
<p class="tc">Serahkan nota ini ke petugas<br>parkir saat keluar</p>
<p class="tc" style="font-weight:normal; font-size:10px;">Berlaku 1 kali, hari ini saja</p>
<p class="tc" style="font-weight:normal; font-size:10px;">Terima kasih</p>

<div class="no-print" style="text-align:center; margin-top:20px;">
	<button onclick="window.print()" style="padding:10px 20px; font-size:14px; cursor:pointer;">Print</button>
	<button onclick="window.close()" style="padding:10px 20px; font-size:14px; cursor:pointer; margin-left:10px;">Close</button>
</div>
<script>
(function(){
  function doPrint(){
    window.print();
    window.onafterprint = function(){ try{ window.close(); }catch(e){} };
  }
  if (document.readyState === 'complete') { setTimeout(doPrint, 200); }
  else { window.addEventListener('load', function(){ setTimeout(doPrint, 200); }); }
})();
</script>
</body>
</html>`

	const w = window.open("", "_blank", `width=${is80mm ? 350 : 220},height=600`)
	if (!w) throw new Error("Gagal membuka jendela print bukti parkir. Cek popup blocker.")
	w.document.write(html)
	w.document.close()
}
