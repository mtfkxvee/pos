/**
 * WebUSB ESC/POS printer utility — supports two independent USB printers:
 *   1. Receipt printer (struk kasir) → pos_usb_printer_receipt
 *   2. Label printer  (cup labels)  → pos_usb_printer_label
 *
 * Windows requirement: replace the printer's USB driver with WinUSB via
 * Zadig (https://zadig.akeo.ie/) before the browser can claim the interface.
 */

import { buildReceiptData, buildShiftClosingData } from "@/utils/bluetoothPrinter"
import { call } from "frappe-ui"
import { buildParkingSlipData, getParkingItems, isOnlyParking } from "@/utils/parking"

const STORAGE_KEY_RECEIPT = "pos_usb_printer_receipt"
const STORAGE_KEY_LABEL = "pos_usb_printer_label"
const STORAGE_KEY_LEGACY = "pos_usb_printer"
const STORAGE_KEY_LABEL_SIZE = "pos_label_size"
const STORAGE_KEY_RECEIPT_WIDTH = "pos_receipt_width"

const RECEIPT_WIDTH_PRESETS = {
	"58": { cols: 32, label: "58mm" },
	"80": { cols: 48, label: "80mm" },
}

export function getReceiptWidth() {
	return localStorage.getItem(STORAGE_KEY_RECEIPT_WIDTH) || "58"
}
export function setReceiptWidth(width) {
	localStorage.setItem(STORAGE_KEY_RECEIPT_WIDTH, width)
}
export function getReceiptCols() {
	return RECEIPT_WIDTH_PRESETS[getReceiptWidth()]?.cols ?? 32
}

const LABEL_SIZE_PRESETS = {
	"60x40": { sizeMM: "60 mm,40 mm", LW: 480, LH: 320 },
	"40x30": { sizeMM: "40 mm,30 mm", LW: 320, LH: 240 },
}

export function getLabelSize() {
	return localStorage.getItem(STORAGE_KEY_LABEL_SIZE) || "60x40"
}
export function setLabelSize(size) {
	localStorage.setItem(STORAGE_KEY_LABEL_SIZE, size)
}

// Migrate old single-printer data to label slot (one-time, at module load)
;(function _migrate() {
	try {
		const old = localStorage.getItem(STORAGE_KEY_LEGACY)
		if (old && !localStorage.getItem(STORAGE_KEY_LABEL)) {
			localStorage.setItem(STORAGE_KEY_LABEL, old)
		}
	} catch {}
})()

// ── Public query helpers ──────────────────────────────────────────────────────

export function isUSBAvailable() {
	return !!navigator?.usb
}

function _readStorage(key) {
	try {
		const raw = localStorage.getItem(key)
		return raw ? JSON.parse(raw) : null
	} catch {
		return null
	}
}

export function getUSBReceiptPrinterName() {
	return _readStorage(STORAGE_KEY_RECEIPT)?.name ?? null
}

export function getUSBLabelPrinterName() {
	return _readStorage(STORAGE_KEY_LABEL)?.name ?? null
}

/** Backward-compat alias for label printer */
export function getUSBPrinterName() {
	return getUSBLabelPrinterName()
}

// ── Device state ─────────────────────────────────────────────────────────────

const _receipt = { device: null, epNum: null }
const _label = { device: null, epNum: null }

// ── Access-denied error message ───────────────────────────────────────────────

const ZADIG_MSG =
	"Akses ditolak (Access denied). Di Windows: uninstall driver printer di Device Manager, " +
	"lalu install WinUSB via Zadig (zadig.akeo.ie), kemudian pair ulang."

// ── Low-level USB helpers ─────────────────────────────────────────────────────

async function _openAndClaim(device) {
	try {
		if (!device.opened) await device.open()
	} catch (err) {
		const msg = (err?.message || "").toLowerCase()
		if (msg.includes("access denied") || msg.includes("access_denied")) {
			throw new Error(ZADIG_MSG)
		}
		throw err
	}

	try {
		if (device.configuration === null) await device.selectConfiguration(1)
	} catch {
		// Some devices don't need explicit configuration selection — ignore
	}

	let lastClaimErr = null
	for (const pass of ["printer", "any"]) {
		for (const iface of device.configuration.interfaces) {
			for (const alt of iface.alternates) {
				if (pass === "printer" && alt.interfaceClass !== 0x07) continue
				for (const ep of alt.endpoints) {
					if (ep.direction !== "out" || ep.type !== "bulk") continue
					try {
						await device.claimInterface(iface.interfaceNumber)
						return ep.endpointNumber
					} catch (err) {
						lastClaimErr = err
					}
				}
			}
		}
	}

	const claimMsg = (lastClaimErr?.message || "").toLowerCase()
	if (claimMsg.includes("access denied") || claimMsg.includes("access_denied")) {
		throw new Error(ZADIG_MSG)
	}
	throw new Error(
		"Tidak ditemukan endpoint bulk OUT yang bisa diklaim. " +
		"Pastikan printer sudah terhubung dan driver WinUSB sudah terpasang via Zadig.",
	)
}

async function _transfer(slot, data) {
	const CHUNK = 4096
	console.log(`[USB] transferring ${data.length} bytes in ${Math.ceil(data.length / CHUNK)} chunk(s)`)
	for (let i = 0; i < data.length; i += CHUNK) {
		const chunk = data.slice(i, i + CHUNK)
		const result = await slot.device.transferOut(slot.epNum, chunk)
		if (result.status !== "ok") {
			console.error(`[USB] transferOut chunk @${i} status: ${result.status}`)
		}
	}
	console.log("[USB] transfer complete")
}

// ── Pairing ───────────────────────────────────────────────────────────────────

async function _pair(storageKey, slot) {
	const device = await navigator.usb.requestDevice({ filters: [{ classCode: 0x07 }] })
	const epNum = await _openAndClaim(device)
	slot.device = device
	slot.epNum = epNum
	const name = device.productName || device.manufacturerName || "USB Printer"
	localStorage.setItem(
		storageKey,
		JSON.stringify({ name, vendorId: device.vendorId, productId: device.productId }),
	)
	return name
}

export async function pairUSBReceiptPrinter() {
	return _pair(STORAGE_KEY_RECEIPT, _receipt)
}

export async function pairUSBLabelPrinter() {
	return _pair(STORAGE_KEY_LABEL, _label)
}

/** Backward-compat alias — pairs label printer */
export async function pairUSBPrinter() {
	return pairUSBLabelPrinter()
}

// ── Remove ────────────────────────────────────────────────────────────────────

function _remove(storageKey, slot) {
	localStorage.removeItem(storageKey)
	if (slot.device) {
		try { slot.device.close() } catch {}
	}
	slot.device = null
	slot.epNum = null
}

export function removeUSBReceiptPrinter() { _remove(STORAGE_KEY_RECEIPT, _receipt) }
export function removeUSBLabelPrinter() { _remove(STORAGE_KEY_LABEL, _label) }

/** Backward-compat alias */
export function removeUSBPrinter() { removeUSBLabelPrinter() }

// ── Connection ────────────────────────────────────────────────────────────────

async function _ensureConnected(storageKey, slot, label) {
	if (slot.device?.opened && slot.epNum !== null) return

	const stored = _readStorage(storageKey)
	if (!stored) throw new Error(`USB printer ${label} belum dipasangkan.`)

	const devices = await navigator.usb.getDevices()
	console.log(`[USB] getDevices() returned ${devices.length} device(s):`, devices.map(d => `${d.productName} [${d.vendorId}:${d.productId}]`))
	console.log(`[USB] looking for vendorId=${stored.vendorId} productId=${stored.productId}`)
	const device = devices.find(
		(d) => d.vendorId === stored.vendorId && d.productId === stored.productId,
	)
	if (!device) {
		console.warn(`[USB] device not found — browser may have lost permission. Available:`, devices)
		throw new Error(
			`Printer USB ${label} tidak ditemukan. Pastikan kabel terhubung, lalu coba lagi atau pair ulang.`,
		)
	}
	slot.epNum = await _openAndClaim(device)
	slot.device = device
}

// ── Receipt print ─────────────────────────────────────────────────────────────

export async function printReceiptUSB(invoiceData) {
	await _ensureConnected(STORAGE_KEY_RECEIPT, _receipt, "struk")

	let totalLoyaltyPoints = null
	if (invoiceData.customer) {
		try {
			totalLoyaltyPoints = await call(
				"pos_next.api.customers.get_customer_loyalty_balance",
				{ customer: invoiceData.customer },
			)
		} catch { /* non-fatal */ }
	}

	// A sale with parking items also gets a parking slip, as its own print
	// job; a sale of only parking gets just the slip (and the drawer kick).
	const onlyParking = isOnlyParking(invoiceData)
	if (!onlyParking) {
		const data = buildReceiptData(invoiceData, totalLoyaltyPoints, getReceiptCols(), true)
		console.log(`[USB] receipt data ${data.length} bytes, cols=${getReceiptCols()}`)
		await _transfer(_receipt, data)
	}
	if (getParkingItems(invoiceData).length) {
		await _transfer(_receipt, buildParkingSlipData(invoiceData, getReceiptCols(), onlyParking))
	}
}

export async function printShiftClosingUSB(closingData) {
	await _ensureConnected(STORAGE_KEY_RECEIPT, _receipt, "struk")
	const data = buildShiftClosingData(closingData, getReceiptCols())
	await _transfer(_receipt, data)
}

// ── Label print ───────────────────────────────────────────────────────────────

// X-Sha grow logo — 100×60 dots, 13 bytes/row (1-bit monochrome TSPL bitmap)
const LOGO_W = 100
const LOGO_H = 60
const LOGO_BPR = 13  // bytes per row = ceil(100/8)
const LOGO_DATA = new Uint8Array([
	0x00,0x00,0x00,0x00,0x00,0x00,0x07,0xff,0x80,0x00,0x00,0x00,0x00,
	0x7f,0xe0,0x3f,0xf0,0x00,0x00,0xe0,0x38,0x40,0x0f,0x00,0x00,0x00,
	0x2f,0xd0,0x0f,0xa0,0x00,0x02,0x1f,0xff,0xa0,0x12,0x00,0x00,0x00,
	0x17,0xe8,0x5f,0x80,0x00,0x09,0xff,0xff,0xa0,0x4f,0x40,0x00,0x00,
	0x0b,0xe0,0xbf,0x40,0x00,0x27,0xff,0xff,0xa0,0x9e,0x00,0x00,0x00,
	0x03,0xf5,0x7e,0x80,0x00,0x4f,0xff,0xff,0x41,0x7c,0x80,0x00,0x00,
	0x05,0xfa,0xfd,0x00,0x00,0x5f,0xf0,0x3c,0xc4,0xfd,0x00,0x00,0x00,
	0x02,0xfd,0xfa,0x00,0x00,0x3f,0x8f,0x63,0x09,0xfa,0x00,0x00,0x00,
	0x01,0x7f,0xf8,0x00,0x00,0xbe,0x61,0x08,0x13,0xf4,0x00,0x00,0x00,
	0x00,0xbf,0xf4,0x00,0x00,0xbc,0xe0,0xe0,0x27,0xe8,0x00,0x18,0x00,
	0x00,0x3f,0xe8,0x00,0x00,0xbf,0x87,0x00,0x4f,0x90,0x01,0x83,0x00,
	0x00,0x5f,0xd0,0x40,0x04,0x9f,0xf8,0x30,0x5f,0x3c,0x0c,0x7c,0x00,
	0x00,0x1f,0xd0,0xbf,0xf0,0x47,0xff,0xc8,0xbe,0x00,0x23,0xfe,0x80,
	0x00,0x1f,0xe8,0xbf,0xf0,0x18,0x0f,0xf5,0x7c,0x7d,0xcf,0xfc,0x00,
	0x00,0xbf,0xf0,0xbf,0xf0,0x00,0xf0,0xfa,0xf8,0xfd,0x3f,0x9e,0x00,
	0x01,0x7f,0xf0,0xbf,0xf0,0x00,0x03,0x38,0xf3,0xfa,0x7c,0x7d,0x00,
	0x02,0xfd,0xfa,0xbf,0xf1,0xf0,0x0c,0x79,0xe7,0x75,0xf0,0xf8,0xa0,
	0x05,0xfa,0xfd,0x40,0x04,0x1f,0xc3,0xf9,0xdc,0xe9,0xc9,0xf2,0x50,
	0x01,0xf9,0x7e,0x80,0x09,0x80,0x7f,0xf1,0xf9,0xc3,0x97,0xf0,0xd0,
	0x0b,0xf4,0x3f,0x40,0x03,0xff,0xff,0xe5,0xf3,0xdf,0x8e,0xf3,0xa0,
	0x17,0xe8,0x3f,0x00,0x17,0xff,0xff,0x9d,0xeb,0xf9,0xf8,0xfe,0x40,
	0x2f,0xd0,0x5f,0xa0,0x17,0xff,0xfe,0x25,0x9b,0xe6,0xf2,0xfc,0x80,
	0x5f,0xa0,0x2f,0xd0,0x13,0xff,0xc1,0x82,0x29,0x99,0x0a,0xf2,0x00,
	0x7f,0xc0,0x1f,0xf8,0x06,0x00,0x78,0x01,0x84,0x60,0xf1,0x08,0x00,
	0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0xe0,0x00,
	0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,
	0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,
	0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,
	0x01,0xfc,0x07,0x0c,0x07,0x80,0x00,0x00,0x00,0x00,0x00,0x00,0x00,
	0x07,0xff,0x0f,0x0f,0x1f,0x80,0xef,0xfe,0x3c,0x00,0x38,0x00,0x60,
	0x1f,0xff,0x9f,0x0f,0x3f,0x87,0xff,0xfe,0x3e,0x00,0xfc,0x01,0xe0,
	0x3f,0xff,0xdf,0x0f,0xff,0x8f,0xdf,0xfe,0x3e,0x01,0xfc,0x03,0xe0,
	0x3f,0xff,0xff,0x0f,0xff,0x9f,0xbf,0xfe,0x3e,0x01,0xfc,0x03,0xe0,
	0x7f,0xff,0xff,0x0f,0xf0,0x3f,0x00,0x3e,0x1e,0x03,0xfe,0x03,0xc0,
	0x7f,0x87,0xff,0x0f,0xc0,0x7e,0x00,0x3e,0x1f,0x03,0xfe,0x07,0xc0,
	0xfe,0x03,0xff,0x0f,0x80,0x7c,0x00,0x3e,0x1f,0x03,0xfe,0x07,0xc0,
	0xfc,0x01,0xff,0x0f,0x80,0x78,0x00,0x3e,0x0f,0x07,0xff,0x07,0x80,
	0xf8,0x00,0xff,0x0f,0x80,0x78,0x00,0x3e,0x0f,0x87,0xdf,0x07,0x80,
	0xf8,0x00,0xff,0x0f,0x80,0xf8,0x00,0x3c,0x0f,0x87,0xdf,0x0f,0x80,
	0xf8,0x00,0xff,0x0f,0x80,0xf8,0x00,0x32,0x07,0x8f,0x8f,0x8f,0x00,
	0xf8,0x00,0xff,0x0f,0x80,0x78,0x00,0x0e,0x07,0x8f,0x8f,0x8f,0x00,
	0xfc,0x01,0xff,0x0f,0x80,0x78,0x00,0x3e,0x07,0xcf,0x07,0xcf,0x00,
	0x7e,0x03,0xff,0x0f,0x80,0x7c,0x00,0x3c,0x07,0xdf,0x07,0xdf,0x00,
	0x7f,0x87,0xff,0x0f,0x80,0x7e,0x00,0x7c,0x03,0xde,0x07,0xde,0x00,
	0x7f,0xff,0xff,0x0f,0x80,0x3f,0x01,0xf8,0x03,0xfe,0x03,0xfe,0x00,
	0x3f,0xff,0xff,0x0f,0x80,0x1f,0xff,0xf0,0x03,0xfe,0x03,0xfe,0x00,
	0x1f,0xff,0xdf,0x0f,0x80,0x0f,0xff,0xe0,0x01,0xfc,0x01,0xfc,0x00,
	0x0f,0xff,0x9f,0x0f,0x80,0x07,0xff,0xc0,0x01,0xfc,0x01,0xfc,0x00,
	0x03,0xfe,0x1f,0x0f,0x80,0x01,0xff,0x00,0x01,0xf8,0x01,0xfc,0x00,
	0x00,0x00,0x1f,0x00,0x00,0x00,0x00,0x00,0x00,0xf8,0x00,0xf8,0x00,
	0x00,0x00,0x3f,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,0x00,
	0x3e,0x00,0x3f,0x00,0x09,0x00,0x00,0x00,0x04,0x00,0x06,0xc0,0x00,
	0x7e,0x00,0x3e,0x18,0x0e,0x00,0x00,0x00,0x04,0x00,0x06,0x80,0x00,
	0x3f,0x00,0x7e,0x19,0x9a,0x60,0x00,0x08,0x0c,0x00,0x5f,0x2c,0x80,
	0x3f,0xc1,0xfc,0x33,0x31,0xe3,0xbd,0xdb,0x9b,0x5c,0xeb,0xfa,0xf0,
	0x1f,0xff,0xfc,0x67,0xb1,0x87,0xb7,0x55,0x16,0xbd,0xdb,0x5d,0xa0,
	0x0f,0xff,0xf8,0x4c,0xe3,0xcf,0xe2,0xfe,0x35,0xff,0x76,0xf7,0x00,
	0x03,0xff,0xe0,0x73,0x63,0x8f,0x41,0x14,0x23,0x29,0x80,0x9a,0x00,
	0x00,0xff,0x80,0x00,0x00,0x02,0x00,0x00,0x00,0x10,0x00,0x00,0x00,
	0x00,0x00,0x00,0x00,0x00,0x0c,0x00,0x00,0x00,0x60,0x00,0x00,0x00,
]).map(b => b ^ 0xFF)

function _buildLabelData(itemName, remarks, copyNum = 0, totalCopies = 0) {
	const now = new Date()
	const dd = String(now.getDate()).padStart(2, "0")
	const mo = String(now.getMonth() + 1).padStart(2, "0")
	const yy = String(now.getFullYear()).slice(-2)
	const hh = String(now.getHours()).padStart(2, "0")
	const mm = String(now.getMinutes()).padStart(2, "0")
	const timestamp = `${dd}/${mo}/${yy} ${hh}:${mm}`
	const safe = (s) => String(s || "").replace(/"/g, "'").replace(/[\r\n]/g, " ").trim()

	const { sizeMM, LW, LH } = LABEL_SIZE_PRESETS[getLabelSize()] ?? LABEL_SIZE_PRESETS["60x40"]
	const M = 3
	const MB = LH === 240 ? 13 : 10
	const FW2 = 12
	const cx = (w) => M + Math.max(0, Math.floor((LW - 2 * M - w) / 2))

	const hasRemarks = !!remarks?.trim()

	// Product name: font "2" xMult=2, yMult=2 → 24px wide × 40px tall
	const itemCharW = FW2 * 2
	const itemH = 40
	const maxPerLine = Math.floor(LW / itemCharW)  // 20 chars per line

	// Word-wrap into max 2 lines
	const rawItem = safe(itemName)
	const itemLines = []
	let cur = ""
	for (const word of rawItem.split(" ")) {
		const w = word.substring(0, maxPerLine)
		if (!cur) {
			cur = w
		} else if ((cur + " " + w).length <= maxPerLine) {
			cur += " " + w
		} else {
			itemLines.push(cur)
			cur = w
			if (itemLines.length === 2) break
		}
	}
	if (cur && itemLines.length < 2) itemLines.push(cur)

	const lineGap = 4
	const remGap = 8, remH = 20

	const contentH = itemLines.length * itemH + (itemLines.length - 1) * lineGap
		+ (hasRemarks ? remGap + remH : 0)

	// Body area: below logo bottom (8+LOGO_H+8) → above time (LH-34)
	const bodyTop = M + LOGO_H + M
	const bodyBottom = LH - MB - 20 - MB
	const blockTop = Math.floor((bodyTop + bodyBottom - contentH) / 2)

	// Split into text-only commands (before and after the binary BITMAP)
	const preCmds = [
		`SIZE ${sizeMM}`,
		"GAP 3 mm,0",
		"SPEED 3",
		"DENSITY 8",
		"DIRECTION 0,0",
		"CODEPAGE UTF-8",
		"CLS",
	]

	const postCmds = []
	itemLines.forEach((line, i) => {
		postCmds.push(`TEXT ${cx(line.length * itemCharW)},${blockTop + i * (itemH + lineGap)},"2",0,2,2,"${line}"`)
	})
	if (hasRemarks) {
		const rem = safe(remarks).substring(0, 40)
		const remY = blockTop + itemLines.length * (itemH + lineGap) - lineGap + remGap
		postCmds.push(`TEXT ${cx(rem.length * FW2)},${remY},"2",0,1,1,"${rem}"`)
	}
	const bottomText = totalCopies > 1 ? `${timestamp} ${copyNum}/${totalCopies}` : timestamp
	postCmds.push(`TEXT ${M},${LH - MB - 20},"2",0,1,1,"${bottomText}"`)
	postCmds.push("PRINT 1,1")

	// BITMAP command header (binary data follows immediately, no quotes)
	const logoX = cx(LOGO_W)
	const enc = new TextEncoder()
	const parts = [
		enc.encode(preCmds.join("\r\n") + "\r\n"),
		enc.encode(`BITMAP ${logoX},${M},${LOGO_BPR},${LOGO_H},0,`),
		LOGO_DATA,
		enc.encode("\r\n"),
		enc.encode(postCmds.join("\r\n") + "\r\n"),
	]

	const total = parts.reduce((s, p) => s + p.length, 0)
	const out = new Uint8Array(total)
	let off = 0
	for (const p of parts) { out.set(p, off); off += p.length }
	return out
}

export async function printLabelUSB(itemName, remarks, copyNum = 0, totalCopies = 0) {
	await _ensureConnected(STORAGE_KEY_LABEL, _label, "label")
	const data = _buildLabelData(itemName, remarks, copyNum, totalCopies)
	await _transfer(_label, data)
}
