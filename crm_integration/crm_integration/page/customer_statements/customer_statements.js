/* global crm_integration */
(() => {
	const api = crm_integration.customer_statements;
	const statementModule = "crm_integration.crm_integration.customer_statement";
	const ledgerModule = "crm_integration.crm_integration.statement_ledger";
	const pageLength = 25;
	const today = () => frappe.datetime.get_today();
	const monthStart = (day) => day.slice(0, 7) + "-01";
	const call = async (module, method, args) =>
		(await frappe.call({ method: module + "." + method, args, type: "POST" })).message;
	const isConflict = (error) =>
		error?.status === 409 ||
		/TimestampMismatch|Conflict/.test(error?.responseJSON?.exc_type || "");
	const pageActive = () => frappe.get_route()[0] === "customer-statements";

	// {% include "crm_integration/crm_integration/page/customer_statements/statement_tables.js" %}
	// {% include "crm_integration/crm_integration/page/customer_statements/statement_drawer.js" %}
	// {% include "crm_integration/crm_integration/page/customer_statements/shipment_review.js" %}

	class StatementDesk {
		constructor(wrapper) {
			this.page = frappe.ui.make_app_page({
				parent: wrapper,
				title: __("Customer Statements"),
				single_column: true,
			});
			this.root = document.createElement("div");
			this.root.className = "cs-workbench cs-desk";
			this.page.main.empty().append(this.root);
			this.filters = {
				company: api.defaultCompany(),
				period: "all",
				query: "",
				customer: "",
				only_with_activity: 0,
				status: "",
				from_date: "",
				to_date: "",
			};
			this.resetPagination();
			this.listSequence = 0;
			this.detailSequence = 0;
			this.docSequence = 0;
			this.pending = new Set();
			this.tab = "statements";
			this.root.addEventListener("click", (event) => this.dispatch(event));
			this.root.addEventListener("change", (event) => {
				const select = event.target.closest("[data-sort-select]");
				if (select) this.sortTable(select.dataset.sortSelect, select);
			});
			$(wrapper).on("hide", () => {
				this.detailSequence++;
				this.docSequence++;
				this.listSequence++;
				clearTimeout(this.searchTimer);
			});
		}
		show() {
			const [, route, company, customer, currency, source, name, order] = frappe.get_route();
			this.detailSequence++;
			this.docSequence++;
			this.listSequence++;
			this.shipment = null;
			this.data = null;
			clearTimeout(this.searchTimer);
			if (route === "balance" && company && customer && currency) {
				this.showBalance({
					company,
					customer,
					currency,
					from_date: "1900-01-01",
					to_date: today(),
					source,
					name,
					order,
				});
				return;
			}
			const tab = route === "balances" ? "balances" : "statements";
			let selectedCompany = this.filters.company;
			if (!route) selectedCompany = api.defaultCompany() || selectedCompany;
			else if (company && ["balances", "statements", "company"].includes(route))
				selectedCompany = company === "~" ? api.defaultCompany() : company;
			if (
				this.tab !== tab ||
				this.filters.company !== selectedCompany ||
				(route === "balances" && this.filters.customer !== (customer || ""))
			)
				this.resetPagination();
			this.tab = tab;
			this.filters.company = selectedCompany;
			if (route === "balances") this.filters.customer = customer || "";
			this.showList(!route || route === "company");
			if (route === "statement" && company) this.openDocument(company);
		}
		setHeading(title, action) {
			this.page.set_title(title);
			this.page.clear_primary_action();
			if (action) this.page.set_primary_action(...action);
		}
		showList(chooseDefault = false) {
			this.setHeading(
				__("Customer Statements"),
				frappe.model.can_create(api.doctype)
					? [__("New Statement"), () => this.newDraft(), "add"]
					: null
			);
			this.root.innerHTML = `<nav class="cs-tabs" aria-label="${esc(
				__("Customer Statements")
			)}">
				${tabButton("statements", __("Statements"), this.tab === "statements", "list-tab")}
				${tabButton("balances", __("Customer Balances"), this.tab === "balances", "list-tab")}</nav>
				<div class="cs-filters"></div><div class="cs-list-results" aria-live="polite"></div><div class="cs-pagination"></div>`;
			this.renderFilters();
			this.loadList(chooseDefault);
		}
		control(parent, fieldtype, fieldname, title, options) {
			const host = document.createElement("div");
			host.className = "cs-filter cs-" + fieldname;
			const caption = document.createElement("label");
			caption.textContent = title;
			caption.htmlFor = "cs-filter-" + fieldname;
			host.append(caption);
			parent.append(host);
			const control = frappe.ui.form.make_control({
				parent: host,
				only_input: true,
				render_input: true,
				df: {
					fieldtype,
					fieldname,
					label: title,
					options,
					onchange: () => {
						const value = control.get_value() || "";
						if (value === this.filters[fieldname]) return;
						this.filters[fieldname] = value;
						this.resetPagination();
						if (fieldname === "company" && value && frappe.get_route()[2] !== value) {
							this.listSequence++;
							if (this.tab === "balances")
								return api.openBalances(value, this.filters.customer);
							return frappe.set_route(
								"customer-statements",
								this.hasStatementFilters() ? "statements" : "company",
								value
							);
						}
						this.loadList(fieldname === "company" && this.tab === "statements");
					},
				},
			});
			control.$input.attr({ id: caption.htmlFor, "aria-label": title });
			if (this.filters[fieldname]) control.set_input(this.filters[fieldname]);
			return control;
		}
		selectFilter(parent, key, title, choices) {
			const host = document.createElement("label");
			host.className = "cs-filter";
			host.innerHTML = `<span>${esc(
				title
			)}</span><select class="form-control input-xs" aria-label="${esc(title)}">
				${choices
					.map(([value, text]) => `<option value="${esc(value)}">${esc(text)}</option>`)
					.join("")}</select>`;
			const select = host.querySelector("select");
			select.value = this.filters[key];
			select.onchange = () => {
				this.filters[key] = select.value;
				this.resetPagination();
				if (key === "period") this.renderFilters();
				this.loadList();
			};
			parent.append(host);
		}
		renderFilters() {
			const host = this.root.querySelector(".cs-filters");
			host.replaceChildren();
			this.control(host, "Link", "company", __("Company"), "Company");
			if (this.tab === "balances") {
				this.control(host, "Link", "customer", __("Customer"), "Customer");
				const label = document.createElement("label");
				label.className = "cs-activity-filter";
				const check = document.createElement("input");
				check.type = "checkbox";
				check.checked = Boolean(this.filters.only_with_activity);
				check.onchange = () => {
					this.filters.only_with_activity = Number(check.checked);
					this.resetPagination();
					this.loadList();
				};
				label.append(
					check,
					document.createTextNode(__("Only show customers with activity"))
				);
				host.append(label);
				return;
			}
			const search = document.createElement("label");
			search.className = "cs-filter cs-search";
			search.innerHTML = `<span>${esc(
				__("Search")
			)}</span><input type="search" class="form-control input-xs"
				placeholder="${esc(__("Customer or statement number"))}" aria-label="${esc(
				__("Customer or statement number")
			)}">`;
			const input = search.querySelector("input");
			input.value = this.filters.query;
			input.oninput = () => {
				clearTimeout(this.searchTimer);
				this.filters.query = input.value.trim();
				this.listSequence++;
				this.resetPagination();
				this.searchTimer = setTimeout(() => this.loadList(), 220);
			};
			host.append(search);
			this.selectFilter(host, "period", __("Period"), [
				["all", __("All Periods")],
				["month", __("This Month")],
				["last", __("Last Month")],
				["custom", __("Custom Range")],
			]);
			if (this.filters.period === "custom") {
				this.control(host, "Date", "from_date", __("From Date"));
				this.control(host, "Date", "to_date", __("To Date"));
			}
			this.selectFilter(host, "status", __("Status"), [
				["", __("All Statuses")],
				["Draft", __("Draft")],
				["Issued", __("Issued")],
				["Void", __("Void")],
			]);
		}
		resetPagination() {
			this.start = 0;
			this.previousStarts = [];
		}
		listSort(tab = this.tab) {
			return (
				this.listSorts?.[tab] || {
					sort_by: tab === "balances" ? "actual_due" : "modified",
					sort_order: "desc",
				}
			);
		}
		sortTable(action, target) {
			if (action === "sort-ledger") {
				return sortLedger(
					this.ledgerSorts,
					this.ledgerTab,
					target,
					this.root.querySelector(".cs-ledger"),
					() => this.renderLedger()
				);
			}
			const current = this.listSort();
			const key = target.classList?.contains("cs-sort-direction")
				? current.sort_by
				: target.dataset.key || target.value;
			clearTimeout(this.searchTimer);
			this.listSorts ||= {};
			this.listSorts[this.tab] = nextTableSort(current, key);
			showPendingCardSort(target, this.listSorts[this.tab]);
			this.resetPagination();
			return this.loadList(false, target);
		}
		previousPage() {
			this.start = this.previousStarts.pop() ?? 0;
			return this.loadList();
		}
		filterValues() {
			const f = this.filters;
			if (this.tab === "balances")
				return {
					company: f.company,
					customer: f.customer || undefined,
					only_with_activity: f.only_with_activity,
				};
			const values = {
				company: f.company,
				query: f.query || undefined,
				status: f.status || undefined,
			};
			if (f.period === "custom")
				Object.assign(values, {
					from_date: f.from_date || undefined,
					to_date: f.to_date || undefined,
				});
			if (f.period === "month")
				Object.assign(values, { from_date: monthStart(today()), to_date: today() });
			if (f.period === "last") {
				const lastDay = frappe.datetime.add_days(monthStart(today()), -1);
				Object.assign(values, { from_date: monthStart(lastDay), to_date: lastDay });
			}
			return values;
		}
		listStatus(text, retry = false) {
			this.rows = [];
			const host = this.root.querySelector(".cs-list-results");
			host.removeAttribute("aria-busy");
			host.innerHTML = `<div class="cs-empty">${esc(text)}
				${retry ? btn("refresh-list", __("Retry")) : ""}</div>`;
			this.root.querySelector(".cs-pagination").replaceChildren();
		}
		async loadList(chooseDefault = false, sortControl = null) {
			const seq = ++this.listSequence;
			const args = { ...this.filterValues(), ...this.listSort() };
			const landing = this.landingBalances;
			this.landingBalances = null;
			if (
				landing &&
				this.tab === "balances" &&
				!this.start &&
				!args.customer &&
				landing.company === args.company &&
				landing.only_with_activity === args.only_with_activity &&
				landing.sort_by === args.sort_by &&
				landing.sort_order === args.sort_order
			)
				return this.renderRows(landing.result);
			if (!args.company) return this.listStatus(__("Select a company to view its records."));
			if (args.from_date && args.to_date && args.to_date < args.from_date)
				return this.listStatus(__("End date must be on or after start date."));
			if (sortControl) {
				this.root.querySelector(".cs-pagination").innerHTML = "";
				this.root.querySelector(".cs-list-results").setAttribute("aria-busy", "true");
			} else {
				this.listStatus(__("Loading…"));
			}
			try {
				const result = await call(
					this.tab === "statements" ? statementModule : ledgerModule,
					this.tab === "statements" ? "list_statements" : "get_customer_balances",
					{ ...args, start: this.start, page_length: pageLength }
				);
				if (seq !== this.listSequence) return;
				if (
					chooseDefault &&
					this.emptyCompanyArchive(result) &&
					frappe.model.can_read(api.doctype) &&
					right(result, "read")
				) {
					const balanceArgs = {
						company: args.company,
						only_with_activity: this.filters.only_with_activity,
						...this.listSort("balances"),
					};
					const balances = await call(ledgerModule, "get_customer_balances", {
						...balanceArgs,
						start: 0,
						page_length: pageLength,
					}).catch(() => null);
					if (seq !== this.listSequence) return;
					if (Array.isArray(balances?.rows)) {
						this.landingBalances = { ...balanceArgs, result: balances };
						// Frappe updates browser history synchronously and settles its route promise later.
						frappe.route_flags.replace_route = true;
						try {
							return api.openBalances(args.company);
						} finally {
							delete frappe.route_flags.replace_route;
						}
					}
				}
				const restore = sortFocus(this.root, sortControl);
				this.renderRows(result || {});
				restore();
			} catch {
				if (seq === this.listSequence) {
					const focused = sortControl && sortControl === document.activeElement;
					this.listStatus(__("Could not load records."), true);
					if (focused) this.root.querySelector('[data-action="refresh-list"]')?.focus();
				}
			}
		}
		hasStatementFilters() {
			const { period, query, status } = this.filters;
			return Boolean(query || status || (period && period !== "all"));
		}
		emptyCompanyArchive(result) {
			return (
				this.tab === "statements" &&
				this.filters.company &&
				!this.start &&
				!this.hasStatementFilters() &&
				result?.total === 0 &&
				result.items?.length === 0
			);
		}
		emptyList(result) {
			const { company } = this.filters;
			if (this.tab === "balances")
				return `<p class="cs-empty">${esc(__("No balances match these filters."))}</p>`;
			if (!this.emptyCompanyArchive(result)) {
				return `<p class="cs-empty">${esc(__("No statements match these filters."))}</p>`;
			}
			const canView =
				frappe.model.can_read(api.doctype) &&
				(!result.permissions || right(result, "read"));
			return `<div class="cs-empty cs-company-empty"><span>${esc(
				__("No saved statements to show for {0}.", [company])
			)}</span>
				${
					canView
						? btn("view-balances", __("View Customer Balances"), {
								style: "btn-primary",
						  })
						: ""
				}</div>`;
		}
		renderRows(result) {
			const statements = this.tab === "statements";
			const rows = statements ? result.items || [] : result.rows || [];
			this.rows = rows;
			if (!rows.length && this.start > 0 && !result.has_more) {
				this.previousPage();
				return;
			}
			const host = this.root.querySelector(".cs-list-results");
			host.removeAttribute("aria-busy");
			host.innerHTML = rows.length
				? statements
					? statementTable(rows, result.totals, this.listSort())
					: balanceTable(rows, this.filters.company, result.totals, this.listSort())
				: this.emptyList(result);
			this.nextStart = statements ? this.start + pageLength : Number(result.next_start);
			const hasNext = statements
				? this.start + rows.length < result.total
				: result.has_more && this.nextStart > this.start;
			const count = statements
				? result.total === 1
					? __("1 statement")
					: __("{0} statements", [result.total || 0])
				: rows.length || this.start || hasNext
				? __("Page {0}", [this.previousStarts.length + 1])
				: "";
			this.root.querySelector(".cs-pagination").innerHTML = `<span>${esc(
				count
			)}</span><div>${
				this.start || hasNext
					? btn("previous", __("Previous"), {
							style: "btn-default",
							disabled: !this.start,
					  }) + btn("next", __("Next"), { style: "btn-default", disabled: !hasNext })
					: ""
			}</div>`;
		}
		openDocument(name) {
			const seq = ++this.docSequence;
			return call(statementModule, "get_statement", { name })
				.then((result) => {
					if (seq === this.docSequence && pageActive())
						this.openDrawer(result.document, result.data);
				})
				.catch(() => {
					if (seq === this.docSequence)
						frappe.show_alert({
							message: __("Could not open the statement."),
							indicator: "red",
						});
				});
		}
		newDraft(scope = {}) {
			if (!frappe.model.can_create(api.doctype)) return;
			const company = scope.company || this.filters.company || "";
			this.docSequence++;
			this.openDrawer({
				company,
				customer: scope.customer || this.filters.customer || "",
				currency:
					scope.currency || (company && window.erpnext?.get_currency(company)) || "",
				from_date: monthStart(today()),
				to_date: today(),
				notes: "",
				status: "Draft",
			});
		}
		openDrawer(doc, data) {
			if (this.drawer) this.drawer.dialog.hide();
			this.drawer = new StatementDrawer(this, doc, data);
		}
		async documentMutation(method, doc, extra = {}, origin = null) {
			const key = doc.name || "__new__";
			if (this.pending.has(key)) return;
			this.pending.add(key);
			origin?.setBusy(true);
			const args = { ...extra };
			if (doc.name) Object.assign(args, { name: doc.name, expected_version: doc.modified });
			const sequence = this.docSequence;
			try {
				const result = await call(statementModule, method, args);
				const messages = {
					save_draft: __("Draft saved."),
					issue_statement: __("Statement issued."),
					delete_draft: __("Draft deleted."),
					void_statement: __("Statement voided."),
					reissue_statement: __("A new draft was created."),
				};
				frappe.show_alert({ message: messages[method], indicator: "green" });
				if (pageActive() && sequence === this.docSequence) {
					if (origin && this.drawer === origin) origin.dialog.hide();
					if (this.tab !== "balance") this.loadList();
					if (method === "reissue_statement" || method === "issue_statement")
						this.openDrawer(result.document, result.data);
				}
			} catch (error) {
				if (origin && this.drawer === origin)
					origin.notice(
						isConflict(error)
							? __("This statement changed. Reopen it to load the latest version.")
							: __(
									"Could not complete the action. Review the message and try again."
							  )
					);
				else if (this.tab !== "balance" && pageActive()) this.loadList();
			} finally {
				this.pending.delete(key);
				origin?.setBusy(false);
			}
		}
		rowAction(action, doc, drawer = null) {
			if (!doc || this.pending.has(doc.name)) return;
			if (action === "open") return this.openDocument(doc.name);
			if (action === "pdf" && doc.status === "Issued") return this.download(doc);
			if (action === "delete" && doc.status === "Draft" && right(doc, "delete")) {
				return frappe.confirm(
					__("Delete draft {0} for {1}?", [esc(doc.name), esc(doc.customer)]),
					() => this.documentMutation("delete_draft", doc, {}, drawer)
				);
			}
			if (action === "issue" && doc.status === "Draft" && right(doc, "submit")) {
				return frappe.confirm(
					__("Issue statement {0} for {1}? Its figures will be frozen.", [
						esc(doc.name),
						esc(doc.customer),
					]),
					() => this.documentMutation("issue_statement", doc, {}, drawer)
				);
			}
			if (action === "void" && doc.status === "Issued" && right(doc, "cancel")) {
				return frappe.prompt(
					{
						fieldtype: "Small Text",
						fieldname: "reason",
						label: __("Reason for Voiding"),
						reqd: 1,
					},
					({ reason }) =>
						this.documentMutation("void_statement", doc, { reason }, drawer),
					__("Void {0}", [esc(doc.name)]),
					__("Void Statement")
				);
			}
			if (action === "reissue" && doc.status === "Void" && right(doc, "create")) {
				return frappe.confirm(
					__("Create a new draft from void statement {0}?", [esc(doc.name)]),
					() => this.documentMutation("reissue_statement", doc, {}, drawer)
				);
			}
		}
		download(doc) {
			const languages = [
				["zh", __("Chinese")],
				["es", __("Spanish")],
				["en", __("English")],
			];
			const current = (frappe.boot.lang || "en").split(/[-_]/)[0];
			const dialog = new frappe.ui.Dialog({
				title: __("Download PDF"),
				fields: [
					{
						fieldtype: "Select",
						fieldname: "language",
						label: __("Language"),
						options: languages.map(([value, label]) => ({ value, label })),
						default: languages.some(([code]) => code === current) ? current : "en",
						reqd: 1,
					},
				],
				primary_action_label: __("Download"),
				primary_action: ({ language }) => {
					const a = document.createElement("a");
					a.href =
						"/api/method/" +
						statementModule +
						".download_pdf?" +
						new URLSearchParams({ name: doc.name, language });
					a.download = "";
					a.click();
					dialog.hide();
				},
			});
			dialog.show();
		}
		showBalance(scope) {
			this.tab = "balance";
			this.scope = scope;
			this.ledgerTab = "receivables";
			this.ledgerSorts = {};
			this.setHeading(__("Customer Balance"));
			this.root.innerHTML = `<div class="cs-detail-heading"><div>${btn(
				"back",
				__("Customer Balances")
			)}
				<h3>${link("Customer", scope.customer)}</h3><p>${esc(scope.company)} <span>·</span> ${esc(
				scope.currency
			)} <span>·</span> ${esc(
				__("As of {0}", [frappe.datetime.str_to_user?.(scope.to_date) || scope.to_date])
			)}</p></div>
				<div class="cs-tools">${
					frappe.model.can_create("Payment Entry")
						? btn("receipt", __("Record Advance"), { style: "btn-default" })
						: ""
				}
				${btn("preview", __("Customer Preview"), { style: "btn-default", disabled: true })}
				${
					frappe.model.can_create(api.doctype)
						? btn("new", __("New Statement"), { style: "btn-primary" })
						: ""
				}</div></div>
				<section class="cs-totals"></section><section class="cs-shipment" hidden></section><div class="cs-ledger"></div>`;
			if (
				scope.source &&
				scope.name &&
				["Sales Order", "Delivery Note"].includes(scope.source)
			) {
				this.shipment = new ShipmentPanel(this, scope);
				this.shipment.load();
			}
			this.loadBalance();
		}
		async loadBalance() {
			const seq = ++this.detailSequence;
			const { company, customer, currency, from_date, to_date } = this.scope;
			const host = this.root.querySelector(".cs-ledger");
			host.innerHTML = `<p class="cs-empty">${esc(__("Loading…"))}</p>`;
			try {
				const data = await call(statementModule, "preview_statement", {
					company,
					customer,
					currency,
					from_date,
					to_date,
				});
				if (seq !== this.detailSequence) return;
				this.data = data;
				this.root.querySelector(".cs-totals").innerHTML = metricStrip(
					data.totals,
					currency,
					data.precision,
					{ liveBalance: true }
				);
				this.root.querySelector('[data-action="preview"]').disabled = false;
				this.renderLedger();
			} catch {
				if (seq === this.detailSequence) {
					this.data = null;
					this.root.querySelector(".cs-totals").replaceChildren();
					this.root.querySelector('[data-action="preview"]').disabled = true;
					host.innerHTML = `<p class="cs-empty">${esc(
						__("Could not load customer balances.")
					)} ${btn("refresh-balance", __("Retry"))}</p>`;
				}
			}
		}
		previewBalance() {
			const scope = this.scope;
			const dialog = new frappe.ui.Dialog({
				title: __("Customer Preview"),
				fields: [
					{
						fieldtype: "Date",
						fieldname: "from_date",
						label: __("From Date"),
						default: monthStart(today()),
						reqd: 1,
					},
					{
						fieldtype: "Date",
						fieldname: "to_date",
						label: __("To Date"),
						default: today(),
						reqd: 1,
					},
				],
				primary_action_label: __("Preview"),
				primary_action: async (period) => {
					if (period.from_date > period.to_date)
						return frappe.msgprint(__("End date must be on or after start date."));
					const { company, customer, currency } = scope;
					const args = { company, customer, currency, ...period };
					dialog.get_primary_btn().prop("disabled", true);
					try {
						const data = await call(statementModule, "preview_statement", args);
						if (this.scope !== scope || !dialog.display || !pageActive()) return;
						dialog.hide();
						clientPreview(args, data);
					} catch {
						frappe.show_alert({
							message: __("Could not refresh statement details."),
							indicator: "red",
						});
					} finally {
						dialog.get_primary_btn().prop("disabled", false);
					}
				},
			});
			dialog.show();
		}
		renderLedger() {
			const html = `<nav class="cs-tabs" aria-label="${esc(
				__("Account Details")
			)}">${ledgerTabs()
				.map(([key, title]) => tabButton(key, title, this.ledgerTab === key, "ledger-tab"))
				.join("")}</nav>${ledgerTable(
				this.ledgerTab,
				this.data,
				this.scope.currency,
				true,
				this.ledgerSorts[this.ledgerTab]
			)}`;
			this.root.querySelector(".cs-ledger").innerHTML = html;
		}
		dispatch(event) {
			const target = event.target.closest("[data-action]");
			if (!target || target.disabled) return;
			const { action, row, key } = target.dataset;
			if (row !== undefined) {
				target.closest("details")?.removeAttribute("open");
				return this.rowAction(action, this.rows[Number(row)]);
			}
			switch (action) {
				case "sort-list":
				case "sort-ledger":
					return this.sortTable(action, target);
				case "view-balances":
					return api.openBalances(this.filters.company);
				case "list-tab":
					this.listSequence++;
					return key === "balances"
						? api.openBalances(this.filters.company)
						: frappe.set_route(
								"customer-statements",
								"statements",
								this.filters.company || "~"
						  );
				case "previous":
					return this.previousPage();
				case "next":
					if (this.nextStart > this.start) {
						this.previousStarts.push(this.start);
						this.start = this.nextStart;
						return this.loadList();
					}
					break;
				case "refresh-list":
					return this.loadList();
				case "ledger-tab":
					this.ledgerTab = key;
					return this.renderLedger();
				case "back":
					return api.openBalances(this.scope.company);
				case "new":
					return this.newDraft(this.scope);
				case "receipt":
					return api.recordAdvance(this.scope.company, this.scope.customer);
				case "preview":
					if (this.data) return this.previewBalance();
					break;
				case "refresh-balance":
					return this.loadBalance();
			}
		}
	}
	Object.assign(api, { StatementDesk, ShipmentPanel, statementTable, ledgerTable });
	frappe.pages["customer-statements"].on_page_load = (wrapper) => {
		wrapper.customerStatements = new StatementDesk(wrapper);
	};
	frappe.pages["customer-statements"].on_page_show = (wrapper) =>
		wrapper.customerStatements.show();
})();
