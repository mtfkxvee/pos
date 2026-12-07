# Copyright (c) 2025, BrainWise and contributors
# For license information, please see license.txt

"""
Sales Invoice Override
Handles wallet payments and additional discount preservation.
"""

import frappe
from frappe.utils import cint, flt
from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
from erpnext.accounts.utils import get_account_currency

def _get_post_change_gl_entries_setting():
	"""
	Get post_change_gl_entries setting compatible with ERPNext v15 and v16.
	"""
	meta = frappe.get_meta("Accounts Settings")
	if meta.has_field("post_change_gl_entries"):
		value = frappe.db.get_single_value("Accounts Settings", "post_change_gl_entries")
		return cint(value) if value is not None else 0

	Singles = frappe.qb.DocType("Singles")
	result = (
		frappe.qb.from_(Singles)
		.select(Singles.value)
		.where(Singles.doctype == "POS Settings")
		.where(Singles.field == "post_change_gl_entries")
		.limit(1)
		.run()
	)
	return cint(result[0][0]) if result else 0


class CustomSalesInvoice(SalesInvoice):

	def set_pos_fields(self, for_validate=False):
		"""
		Override to preserve item rates and discount_amount across every validate
		cycle triggered by save() and submit().

		ERPNext's set_pos_fields() resets ignore_pricing_rule from POS Profile (=0)
		and may re-evaluate item pricing rules — clearing discounts and reverting
		item.rate to price_list_rate when a rule is future-dated or inactive.

		Strategy:
		- Snapshot item rates BEFORE super() runs
		- Restore them AFTER (handles both flag-present and flag-absent/reload cases)
		- Re-enforce ignore_pricing_rule=1 using BOTH the saved pre-super value
		  AND the flag, so it works even when submit() reloads the document from DB
		  (flags lost but ignore_pricing_rule=1 is already in DB from prior save)
		"""
		super().set_pos_fields(for_validate=for_validate)

		# Re-enforce ignore_pricing_rule — super() resets it from POS Profile (=0).
		if (
			self.flags.get("pos_next_ignore_pricing_rule")
			or cint(self.ignore_pricing_rule)
		):
			self.ignore_pricing_rule = 1

		intended = self.flags.get("pos_next_discount_amount")
		if intended is not None:
			self.additional_discount_percentage = 0
			self.discount_amount = flt(intended)

	def validate(self):
		"""
		Override validate to:
		1. Snapshot item rates before super().validate() so ERPNext cannot revert them.
		2. Restore payments if ERPNext's validate() cleared them.
		3. Preserve the fixed discount_amount after super().validate() recalculates it.
		"""
		intended_da = self.flags.get("pos_next_discount_amount")

		self._normalize_free_item_rows()

		# Snapshot item rates BEFORE super().validate().
		# ERPNext's set_pos_fields() (called inside super()) resets ignore_pricing_rule
		# from POS Profile and re-evaluates item rules, reverting item.rate to
		# price_list_rate for future-dated rules.  We snapshot using item.name (stable
		# DB key) so we can restore even when ERPNext replaces the item objects.
		use_pnp = (
			self.flags.get("pos_next_ignore_pricing_rule")
			or cint(self.ignore_pricing_rule)
		)
		item_snapshots = {}
		if use_pnp:
			for item in self.get("items", []):
				key = item.name or f"{item.item_code}_{item.idx}"
				plr = flt(item.price_list_rate or item.rate)
				da = flt(item.discount_amount)
				# When item has an explicit discount_amount, snapshot price_list_rate as
				# the rate. ERPNext computes net = rate × qty - discount_amount, so if
				# rate is already the net rate (price_list_rate - discount/qty), the
				# discount gets applied twice on each validate cycle (cascading deduction).
				# Using price_list_rate as the snapshot rate keeps the calculation stable.
				if cint(item.get("is_free_item")):
					snapshot_rate = 0
				else:
					snapshot_rate = plr if da > 0 else flt(item.rate)
				item_snapshots[key] = {
					"rate": snapshot_rate,
					"price_list_rate": plr,
					"discount_percentage": flt(item.discount_percentage),
					"discount_amount": da,
					"pricing_rules": item.get("pricing_rules") or "",
				}

		# Snapshot DB payment count before super() touches payments
		db_payment_count = 0
		if self.name and not self.is_new():
			try:
				db_payment_count = frappe.db.count(
					"Sales Invoice Payment", {"parent": self.name}
				)
			except Exception:
				pass

		# For return invoices: copy debit_to from original invoice BEFORE super().validate()
		# so ERPNext's validate_return_against_account() sees the correct account.
		if cint(self.is_return) and self.return_against and cint(self.is_pos):
			try:
				original_debit_to = frappe.db.get_value(
					"Sales Invoice", self.return_against, "debit_to"
				)
				if original_debit_to:
					self.debit_to = original_debit_to
			except Exception as e:
				frappe.log_error(
					f"POS Next: failed to copy debit_to in validate from {self.return_against}: {e}",
					"POS Return Debit To"
				)

		super().validate()

		# Restore item rates after super().validate() — uses item.name as stable key
		if use_pnp and item_snapshots:
			self.ignore_pricing_rule = 1
			for item in self.get("items", []):
				key = item.name or f"{item.item_code}_{item.idx}"
				snap = item_snapshots.get(key)
				if snap:
					item.rate = snap["rate"]
					item.price_list_rate = snap["price_list_rate"]
					item.discount_percentage = snap["discount_percentage"]
					item.discount_amount = snap["discount_amount"]
					item.pricing_rules = snap["pricing_rules"]
					# Clear margin bookkeeping ERPNext's own calculate_margin() may have
					# set during super().validate(). pos_next never uses these fields —
					# but if they were set once (whenever item.rate briefly exceeded a
					# not-yet-corrected item.price_list_rate during that internal pass),
					# they stick around and get reapplied on the NEXT calculate_margin()
					# call below (self.calculate_taxes_and_totals()): with rate now
					# restored to equal price_list_rate, calculate_margin()'s first
					# branch (rate > price_list_rate) no longer matches, so it falls
					# through to reusing the stale margin_rate_or_amount, producing
					# rate_with_margin = price_list_rate + stale_margin — silently
					# inflating item.rate. Resetting here every cycle prevents that.
					item.margin_type = None
					item.margin_rate_or_amount = 0
					item.rate_with_margin = 0

			# Also restore invoice-level discount before recalculating totals,
			# so calculate_taxes_and_totals() uses the correct discount_amount.
			if intended_da is not None:
				self.discount_amount = flt(intended_da)
				self.additional_discount_percentage = 0

			# Recompute net_total / grand_total from restored item rates.
			# super().validate() computed net_total using the wrong (reverted) rates;
			# after our restore, item.amount is still stale — recalculate to fix it.
			# calculate_taxes_and_totals() is safe here: it is purely mathematical
			# and does not call validate() or apply pricing rules.
			self.calculate_taxes_and_totals()

		# Restore payments if cleared by super().validate().
		# Skip if submit_invoice already locked in correct amounts (pos_next_payments_locked)
		# — restoring from DB would overwrite the just-applied split payment amounts.
		if db_payment_count and not self.get("payments") and not self.flags.get("pos_next_payments_locked"):
			try:
				db_payments = frappe.get_all(
					"Sales Invoice Payment",
					filters={"parent": self.name},
					fields=["mode_of_payment", "amount", "base_amount", "type", "account"],
					order_by="idx asc",
				)
				if db_payments:
					self.set("payments", db_payments)
					total_paid = sum(flt(p.get("amount", 0)) for p in db_payments)
					self.paid_amount = total_paid
					loyalty_amt = flt(self.loyalty_amount or 0)
					write_off_amt = flt(self.write_off_amount or 0)
					self.outstanding_amount = max(
						0,
						flt(self.grand_total) - total_paid - loyalty_amt - write_off_amt,
					)
					self.set_status()
			except Exception as e:
				frappe.log_error(
					f"POS Next: failed to restore payments for {self.name}: {e}",
					"POS Payment Restore"
				)

		# Safety net: ensure outstanding is never wrong for POS invoices.
		# ERPNext's calculate_outstanding_amount() skips recalculation when the
		# payments child table is empty, so a frontend bug sending outstanding=0
		# with paid_amount=0 would slip through undetected.
		if cint(self.is_pos) and not cint(self.is_return):
			_paid = flt(self.paid_amount or 0)
			_loyalty = flt(self.loyalty_amount or 0)
			_write_off = flt(self.write_off_amount or 0)
			_expected = max(0, flt(self.grand_total) - _paid - _loyalty - _write_off)
			if flt(self.outstanding_amount) != _expected:
				self.outstanding_amount = _expected
				self.set_status()

		# Restore fixed discount if pricing rule recalculated it from percentage
		if intended_da is not None and (
			flt(self.discount_amount) != flt(intended_da)
			or flt(self.additional_discount_percentage) != 0
		):
			self.discount_amount = flt(intended_da)
			self.additional_discount_percentage = 0
			# Recalculate rather than set grand_total directly: the discount has to
			# be spread over the items (net_amount / distributed_discount_amount),
			# which is what the GL entries are built from. Setting only the header
			# left the items on the old discount and GL Debit != Credit.
			# calculate_taxes_and_totals() does not call validate()/set_pos_fields().
			self.calculate_taxes_and_totals()
			# Recalculate outstanding from corrected grand_total
			total_paid = sum(
				flt(getattr(p, "amount", 0) if hasattr(p, "amount") else p.get("amount", 0))
				for p in (self.get("payments") or [])
			)
			loyalty_amt = flt(self.loyalty_amount or 0)
			write_off_amt = flt(self.write_off_amount or 0)
			self.outstanding_amount = max(
				0,
				flt(self.grand_total) - total_paid - loyalty_amt - write_off_amt,
			)
			self.set_status()

		# Grand total lock: submit_invoice() sets pos_next_ui_grand_total on the
		# in-memory doc before save() so this flag survives both the pre-submit
		# save() and the submit() call (same Python object). If ERPNext's
		# calculate_taxes_and_totals() produced a grand_total that doesn't match
		# what the cashier confirmed, force it to the UI value here — this is the
		# last line of defence that wins over all recalculation cycles.
		_locked_gt = self.flags.get("pos_next_ui_grand_total")
		if _locked_gt and cint(self.is_pos) and not cint(self.is_return):
			_locked_gt = flt(_locked_gt)
			# Lock to what the cashier collected by moving the invoice discount.
			# The cashier's round-to-100 can round UP ("Pembulatan +N", N < 100),
			# which makes the discount slightly negative — fine, ERPNext books it
			# on the credit side. A bigger gap with ERPNext's total below the
			# cashier's is not rounding (e.g. a qty stored with less precision):
			# don't paper over it, keep ERPNext's figure.
			_gap = flt(self.grand_total) - _locked_gt
			_target_da = flt(self.discount_amount) + _gap
			if abs(_gap) > 1 and (_target_da >= 0 or abs(_gap) < 100):
				self._lock_grand_total(_locked_gt)
				_total_paid = sum(
					flt(getattr(p, "amount", 0) if hasattr(p, "amount") else p.get("amount", 0))
					for p in (self.get("payments") or [])
				)
				self.outstanding_amount = max(
					0,
					_locked_gt
					- _total_paid
					- flt(self.loyalty_amount or 0)
					- flt(self.write_off_amount or 0),
				)
				# Change was worked out from the pre-lock total.
				if flt(self.change_amount):
					self.change_amount = max(0, _total_paid - _locked_gt - flt(self.write_off_amount or 0))
					self.base_change_amount = self.change_amount
				self.set_status()

	def _lock_grand_total(self, locked_gt):
		"""Bring grand_total to ``locked_gt`` by moving the invoice discount.

		The discount is changed and the totals recalculated, so ERPNext spreads
		it over the items (net_amount / distributed_discount_amount) — the GL
		books revenue and the discount from those. Setting discount_amount and
		grand_total on the header alone left the items on the old discount and
		made the GL unbalanced (Debit != Credit by exactly that difference).
		Moving the discount by the remaining gap converges in one step; the
		extra rounds only absorb item-level rounding.
		"""
		for _ in range(3):
			gap = flt(self.grand_total) - locked_gt
			if abs(gap) < 0.005:
				break
			new_da = flt(self.discount_amount) + gap
			# Later validate cycles (save -> submit) restore this value.
			self.flags.pos_next_discount_amount = new_da
			self.discount_amount = new_da
			self.additional_discount_percentage = 0
			if not self.apply_discount_on:
				self.apply_discount_on = "Grand Total"
			self.calculate_taxes_and_totals()

	def _normalize_free_item_rows(self):
		"""Give promo free rows ERPNext's shape: list price, rate 0, 100% off,
		discount_amount = the list price PER UNIT.

		ERPNext posts discount_amount × qty to the item's discount account. POS
		clients sent free rows with price_list_rate 0 and the LINE total in
		discount_amount (72 free at 6.000 → 432.000), so GL posted 432.000 × 72.
		Clients not yet updated (offline desktop queues) keep sending that, so
		the unit price is recovered from the line total when price_list_rate is
		missing. Runs on every path, including submit_invoice's resumed-draft
		branch that skips update_invoice().
		"""
		if not cint(self.is_pos):
			return

		for item in self.get("items", []):
			if not cint(item.get("is_free_item")):
				continue
			unit_price = flt(item.price_list_rate)
			if not unit_price:
				qty = abs(flt(item.qty)) or 1
				unit_price = flt(item.discount_amount) / qty
			unit_price = flt(unit_price, item.precision("price_list_rate"))
			item.price_list_rate = unit_price
			item.rate = 0
			item.discount_percentage = 100
			item.discount_amount = unit_price

	def get_gl_entries(self, warehouse_account=None):
		"""
		Override to add discount GL entries:
		1. DR custom_discount_account for item-level pricing rule discounts
		2. Adjustment entries to re-route transaction-level promo discount
		   from diskon_akun (Potongan Penjualan) to the promo account
		"""
		gl_entries = super().get_gl_entries(warehouse_account)

		if not cint(self.is_pos):
			return gl_entries

		# Item-level pricing rule discount GL entries
		self._add_pricing_rule_discount_gl_entries(gl_entries)

		# Transaction-level promo discount re-routing.
		# ERPNext already creates DR diskon_akun for the full discount_amount
		# via additional_discount_account. We add adjustment entries to
		# re-route the promo portion to the pricing rule's custom_discount_account:
		#   DR promo_account: promo_amount   (record promo discount separately)
		#   CR diskon_akun:   promo_amount   (cancel that portion from potongan)
		# Net: diskon_akun receives only the manual portion.
		self._adjust_promo_transaction_discount_gl(gl_entries)

		# POS Coupon discount: same idea, routed to the coupon's own discount account.
		self._adjust_coupon_discount_gl(gl_entries)

		return gl_entries

	def on_submit(self):
		super().on_submit()
		self._track_coupon_usage(+1)

	def on_cancel(self):
		super().on_cancel()
		self._track_coupon_usage(-1)

	def _pos_coupon_rows(self):
		"""[(coupon name, discount amount)] for every POS Coupon on this invoice.

		Read from the custom_pos_coupons table; an invoice saved before coupons
		could be stacked only has custom_pos_coupon / custom_coupon_discount_amount.
		"""
		rows = [
			(row.coupon, flt(row.discount_amount))
			for row in (self.get("custom_pos_coupons") or [])
			if row.get("coupon")
		]
		if rows:
			return rows
		coupon = self.get("custom_pos_coupon")
		if coupon:
			return [(coupon, flt(self.get("custom_coupon_discount_amount") or 0))]
		return []

	def _track_coupon_usage(self, delta):
		"""Count this invoice against each POS Coupon's `used` (+1 on submit, -1 on cancel)."""
		if cint(self.get("is_return")):
			return
		try:
			from pos_next.pos_next.doctype.pos_coupon.pos_coupon import adjust_coupon_usage

			for coupon in dict.fromkeys(name for name, _amount in self._pos_coupon_rows()):
				adjust_coupon_usage(coupon, delta)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "POS Coupon usage tracking")

	def _adjust_coupon_discount_gl(self, gl_entries):
		"""Re-route each coupon's portion of the invoice discount from diskon_akun
		(Potongan Penjualan) to that coupon's Discount Account:
		  DR coupon.discount_account : coupon_amount
		  CR diskon_akun             : coupon_amount
		A coupon without a Discount Account stays in Potongan Penjualan.
		"""
		rows = [(c, amount) for c, amount in self._pos_coupon_rows() if amount > 0.01]
		if not rows:
			return

		diskon_akun = self.get("additional_discount_account") or self._get_diskon_akun()
		if not diskon_akun:
			return

		# Never re-route more than what is left of the invoice discount once the
		# transaction-level promo portion has been taken out; coupons take from
		# it in the order they were applied.
		available = max(
			flt(self.discount_amount) - flt(self.get("custom_promo_discount_amount") or 0), 0
		)
		for coupon, amount in rows:
			amount = flt(min(amount, available), self.precision("discount_amount"))
			if amount <= 0.01:
				break
			available -= amount
			coupon_account = frappe.db.get_value("POS Coupon", coupon, "discount_account")
			if not coupon_account or coupon_account == diskon_akun:
				continue
			self._append_coupon_gl(gl_entries, coupon, coupon_account, diskon_akun, amount)

	def _append_coupon_gl(self, gl_entries, coupon, coupon_account, diskon_akun, coupon_amount):
		remarks = f"POS Coupon: {coupon}"
		gl_entries.append(
			self.get_gl_dict(
				{
					"account": coupon_account,
					"debit": coupon_amount,
					"debit_in_account_currency": coupon_amount,
					"against": self.customer,
					"cost_center": self.cost_center,
					"remarks": remarks,
				},
				item=self,
			)
		)
		gl_entries.append(
			self.get_gl_dict(
				{
					"account": diskon_akun,
					"credit": coupon_amount,
					"credit_in_account_currency": coupon_amount,
					"against": self.customer,
					"cost_center": self.cost_center,
					"remarks": remarks,
				},
				item=self,
			)
		)

	def _get_diskon_akun(self):
		"""Resolve discount account from POS Profile."""
		if not self.pos_profile:
			return None
		for fieldname in ("custom_diskon_akun", "diskon_akun", "discount_account"):
			if not frappe.db.has_column("POS Profile", fieldname):
				continue
			try:
				val = frappe.db.get_value("POS Profile", self.pos_profile, fieldname)
				if val:
					return val
			except Exception:
				pass
		return None

	def _adjust_promo_transaction_discount_gl(self, gl_entries):
		"""
		Re-route the transaction-level promo portion of additional_discount
		from diskon_akun to the pricing rule's custom_discount_account.
		"""
		try:
			promo_amount = flt(self.get("custom_promo_discount_amount") or 0)
		except Exception:
			return

		if promo_amount <= 0.01:
			return

		# diskon_akun: where ERPNext already debited the full discount
		diskon_akun = (
			self.get("additional_discount_account")
			or self._get_diskon_akun()
		)
		if not diskon_akun:
			return

		# promo_account was resolved in submit_invoice (before pricing_rules child
		# table gets cleared by ERPNext's validate with ignore_pricing_rule=1)
		# and stored in flags so it survives to GL time.
		promo_account = self.flags.get("pos_next_promo_account")

		if not promo_account or promo_account == diskon_akun:
			return

		promo_amount = min(promo_amount, flt(self.discount_amount))
		cost_center = self.cost_center

		# DR promo account (records the promo discount)
		gl_entries.append(
			self.get_gl_dict(
				{
					"account": promo_account,
					"debit": promo_amount,
					"debit_in_account_currency": promo_amount,
					"against": self.customer,
					"cost_center": cost_center,
				},
				item=self,
			)
		)
		# CR diskon_akun (cancels the promo portion from Potongan Penjualan)
		gl_entries.append(
			self.get_gl_dict(
				{
					"account": diskon_akun,
					"credit": promo_amount,
					"credit_in_account_currency": promo_amount,
					"against": self.customer,
					"cost_center": cost_center,
				},
				item=self,
			)
		)

	def _add_pricing_rule_discount_gl_entries(self, gl_entries):
		"""
		For each item that has pricing_rules + discount_amount, check if any of
		those rules have custom_discount_account filled. If yes, create:
		  DR custom_discount_account  (discount amount)
		  CR income_account           (restore revenue to full price)

		This routes the pricing rule discount to the configured promo account
		instead of silently reducing revenue.
		"""
		if not frappe.db.has_column("Pricing Rule", "custom_discount_account"):
			return

		for item in self.get("items", []):
			if cint(item.get("is_free_item")):
				continue

			# discount_amount on the item is per-unit (ERPNext convention).
			# Multiply by qty to get the total row discount for the GL entry.
			discount_per_unit = flt(item.get("discount_amount"))
			item_qty_gl = flt(item.get("qty") or 1)
			discount_amount = flt(discount_per_unit * item_qty_gl)
			pricing_rules_str = (item.get("pricing_rules") or "").strip()
			income_account = item.get("income_account")

			if not discount_amount:
				continue
			if not pricing_rules_str:
				continue
			if not income_account:
				continue

			rule_names = [r.strip() for r in pricing_rules_str.split(",") if r.strip()]

			discount_account = None
			for rule_name in rule_names:
				try:
					acct = frappe.db.get_value("Pricing Rule", rule_name, "custom_discount_account")
					if acct:
						discount_account = acct
						break
				except Exception:
					continue

			if not discount_account:
				continue

			cost_center = item.get("cost_center") or self.cost_center

			# DR: promo discount account (records the discount as a separate expense/contra-revenue)
			# Pass item= for cost_center/project context only
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": discount_account,
						"debit": discount_amount,
						"debit_in_account_currency": discount_amount,
						"credit": 0,
						"credit_in_account_currency": 0,
						"against": self.customer,
						"cost_center": cost_center,
						"remarks": f"Pricing Rule Discount: {pricing_rules_str}",
					},
					item=item,
				)
			)

			# CR: income account (restores revenue to full price_list_rate)
			# Do NOT pass item= here — passing item= to an income account entry
			# causes ERPNext to treat it as a sales deduction (DR) instead of CR.
			account_currency = get_account_currency(income_account)
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": income_account,
						"credit": discount_amount,
						"credit_in_account_currency": discount_amount,
						"debit": 0,
						"debit_in_account_currency": 0,
						"against": self.customer,
						"cost_center": cost_center,
						"remarks": f"Pricing Rule Discount: {pricing_rules_str}",
					},
					account_currency,
				)
			)

	def make_pos_gl_entries(self, gl_entries):
		"""
		Override to add party information for wallet payment accounts.
		"""
		if cint(self.is_pos):
			skip_change_gl_entries = not _get_post_change_gl_entries_setting()

			for payment_mode in self.payments:
				if skip_change_gl_entries and payment_mode.account == self.account_for_change_amount:
					payment_mode.base_amount -= flt(self.change_amount)

				if payment_mode.amount:
					gl_entries.append(
						self.get_gl_dict(
							{
								"account": self.debit_to,
								"party_type": "Customer",
								"party": self.customer,
								"against": payment_mode.account,
								"credit": payment_mode.base_amount,
								"credit_in_account_currency": payment_mode.base_amount
								if self.party_account_currency == self.company_currency
								else payment_mode.amount,
								"against_voucher": self.return_against
								if cint(self.is_return) and self.return_against
								else self.name,
								"against_voucher_type": self.doctype,
								"cost_center": self.cost_center,
							},
							self.party_account_currency,
							item=self,
						)
					)

					payment_mode_account_currency = get_account_currency(payment_mode.account)
					party_type, party = self.get_party_and_party_type_for_pos_gl_entry(
						payment_mode.mode_of_payment, payment_mode.account
					)

					gl_entries.append(
						self.get_gl_dict(
							{
								"account": payment_mode.account,
								"party_type": party_type,
								"party": party,
								"against": self.customer,
								"debit": payment_mode.base_amount,
								"debit_in_account_currency": payment_mode.base_amount
								if payment_mode_account_currency == self.company_currency
								else payment_mode.amount,
								"cost_center": self.cost_center,
							},
							payment_mode_account_currency,
							item=self,
						)
					)

			if not skip_change_gl_entries:
				if hasattr(self, "get_gle_for_change_amount"):
					gl_entries.extend(self.get_gle_for_change_amount())
				else:
					self.make_gle_for_change_amount(gl_entries)

	def before_submit(self):
		"""
		Override debit_to with custom_receiveable from POS Profile (Pay-on-Account only).
		Must set debit_to BEFORE calling super().before_submit() so ERPNext's
		validate_return_against_account sees the correct account.
		"""
		if cint(self.is_pos) and self.pos_profile:
			if cint(self.is_return) and self.return_against:
				# Copy debit_to from original invoice before ERPNext validates it
				try:
					original_debit_to = frappe.db.get_value(
						"Sales Invoice", self.return_against, "debit_to"
					)
					if original_debit_to:
						self.debit_to = original_debit_to
				except Exception as e:
					frappe.log_error(
						f"POS Next: failed to copy debit_to from {self.return_against}: {e}",
						"POS Return Debit To"
					)
			else:
				# Apply custom_receiveable for ALL regular POS invoices (paid or credit)
				try:
					custom_receiveable = frappe.db.get_value(
						"POS Profile", self.pos_profile, "custom_receiveable"
					)
					if custom_receiveable:
						self.debit_to = custom_receiveable
				except Exception as e:
					frappe.log_error(
						f"POS Next: failed to set custom_receiveable on {self.name}: {e}",
						"POS Custom Receivable"
					)

		try:
			super().before_submit()
		except AttributeError:
			pass

	def delete_loyalty_point_entry(self):
		"""
		Skip ERPNext's native delete+recreate of the original invoice's
		Loyalty Point Entry when a POS return is submitted.

		ERPNext's Sales Invoice.on_submit(), for return invoices, calls
		`against_si_doc.delete_loyalty_point_entry()` followed by
		`against_si_doc.make_loyalty_point_entry()` to adjust the original
		invoice's earned points to the post-return total. When those points
		have already been redeemed elsewhere, ERPNext throws
		"Sales Invoice can't be cancelled since the Loyalty Points earned
		has been redeemed..." — which blocks the ENTIRE return submission.

		pos_next handles loyalty point reversal for POS returns itself via
		a proportional adjustment (see
		pos_next.api.invoices._reverse_loyalty_points_for_return), which
		creates a separate negative entry instead of deleting/recreating
		the original — so it works even when points were redeemed. Skip
		ERPNext's native handling for POS invoices entirely; flag so the
		paired make_loyalty_point_entry() call (on this same instance, right
		after, in ERPNext's on_submit) is skipped too — avoiding a duplicate
		earn entry.
		"""
		if cint(self.is_pos):
			self.flags.pos_next_skip_loyalty_recreate = True
			return

		return super().delete_loyalty_point_entry()

	def make_loyalty_point_entry(self):
		"""
		Paired with delete_loyalty_point_entry() above — see its docstring.
		Skip ERPNext's native re-creation of the earn entry when this is
		being called as part of a POS return's post-return adjustment
		(flag set by our delete_loyalty_point_entry override on this same
		document instance). Normal POS invoice submission (which never
		calls delete_loyalty_point_entry first) is unaffected.
		"""
		if self.flags.get("pos_next_skip_loyalty_recreate"):
			return

		return super().make_loyalty_point_entry()

	def get_party_and_party_type_for_pos_gl_entry(self, mode_of_payment, account):
		"""
		Get party type and party for wallet payment GL entries.
		"""
		is_wallet_mode_of_payment = frappe.db.get_value(
			"Mode of Payment", mode_of_payment, "is_wallet_payment"
		)

		party_type, party = "", ""
		if is_wallet_mode_of_payment:
			party_type, party = "Customer", self.customer

		return party_type, party
