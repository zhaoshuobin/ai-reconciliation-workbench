/* ==================================================================
 * AI Reconciliation & HITL Workbench — front-end controller
 * Vanilla ES6+, zero dependencies, zero float arithmetic.
 * 所有金额均以字符串原样渲染，任何计算都只发生在后端 Decimal 层。
 * ================================================================== */

(() => {
  "use strict";

  const API = {
    health: "/health",
    stats: "/api/stats",
    skus: "/api/skus",
    skuAlias: (code) => `/api/skus/${encodeURIComponent(code)}/aliases`,
    customers: "/api/customers",
    samples: "/api/eval-samples?limit=50",
    orders: "/api/orders",
    voidOrder: (id) => `/api/orders/${id}/void`,
    auditLogs: (id) => `/api/orders/${id}/audit-logs`,
    reconcile: "/api/orders/reconcile",
    decision: (id) => `/api/orders/${id}/decision`,
  };

  const STATUS_META = {
    PENDING: { text: "待处理", cls: "badge-pending" },
    INTERRUPTED: { text: "待人工审批", cls: "badge-interrupted" },
    APPROVED: { text: "已通过", cls: "badge-approved" },
    REJECTED: { text: "已驳回", cls: "badge-rejected" },
    VOIDED: { text: "已作废", cls: "badge-voided" },
  };

  const LABEL_META = {
    NORMAL: { short: "正常单", cls: "label-normal" },
    MATH_ERROR: { short: "算错总价", cls: "label-math" },
    PRICE_DEVIATION: { short: "价格偏离", cls: "label-deviation" },
    MISSING_OR_TYPO: { short: "缺漏或错别", cls: "label-missing" },
  };

  const SAMPLE_LABELS = ["NORMAL", "MATH_ERROR", "PRICE_DEVIATION", "MISSING_OR_TYPO"];

  const FILTERS = [
    { key: "ALL", text: "全部" },
    { key: "INTERRUPTED", text: "待审批" },
    { key: "APPROVED", text: "已通过" },
    { key: "REJECTED", text: "已驳回" },
    { key: "VOIDED", text: "已作废" },
  ];

  const state = {
    orders: [],
    skus: [],
    customers: [],
    samples: [],
    sampleCursor: {},
    searchQuery: "",
    activeView: "workbench",
    selectedId: null,
    filter: "ALL",
    submitting: false,
    deciding: false,
    booted: false,
  };

  const els = {};

  /* ---------------------------- utilities ---------------------------- */

  function esc(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  /** 金额只做字符串展示，绝不在前端做任何算术。 */
  function money(value) {
    if (value === null || value === undefined || value === "") {
      return '<span class="muted">—</span>';
    }
    return `<span class="mono">¥ ${esc(String(value))}</span>`;
  }

  function plainMoney(value) {
    if (value === null || value === undefined || value === "") return "—";
    return `¥ ${String(value)}`;
  }

  function statusMeta(status) {
    return STATUS_META[status] || { text: status || "未知", cls: "badge-pending" };
  }

  function labelChip(label) {
    if (!label) return '<span class="muted">—</span>';
    const meta = LABEL_META[label];
    const cls = meta ? meta.cls : "";
    const text = meta ? `${label} · ${meta.short}` : String(label);
    return `<span class="chip label-chip ${cls}">${esc(text)}</span>`;
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    const s = String(iso).replace("T", " ");
    return esc(s.slice(0, 19));
  }

  function truncate(text, max) {
    const s = String(text || "").replace(/\s+/g, " ").trim();
    return s.length > max ? `${s.slice(0, max)}…` : s;
  }

  function generateKey() {
    const rand =
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? crypto.randomUUID().replace(/-/g, "").slice(0, 10)
        : Math.random().toString(36).slice(2, 12);
    return `ui-${Date.now().toString(36)}-${rand}`;
  }

  function getCurrentRole() {
    const sel = document.getElementById("role-select");
    return (sel && sel.value) || "REVIEWER";
  }

  async function apiFetch(path, options = {}) {
    const baseHeaders = {
      "Content-Type": "application/json",
      "X-User-Role": getCurrentRole(),
    };
    const mergedHeaders = Object.assign(baseHeaders, options.headers || {});
    const init = Object.assign({}, options, { headers: mergedHeaders });
    const res = await fetch(path, init);
    const text = await res.text();
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (_) {
        data = text;
      }
    }
    if (!res.ok) {
      let detail = (data && data.detail) || res.statusText || "请求失败";
      if (Array.isArray(detail)) {
        detail = detail.map((d) => (d && d.msg) || JSON.stringify(d)).join("；");
      } else if (typeof detail === "object") {
        detail = JSON.stringify(detail);
      }
      throw new Error(`${res.status} · ${detail}`);
    }
    return data;
  }

  /* ------------------------------ toasts ----------------------------- */

  function toast(message, kind = "info") {
    const node = document.createElement("div");
    node.className = `toast toast-${kind}`;
    const dot = document.createElement("span");
    dot.className = "toast-dot";
    const body = document.createElement("span");
    body.textContent = message;
    node.append(dot, body);
    els.toastStack.appendChild(node);

    window.setTimeout(() => {
      node.classList.add("is-leaving");
      window.setTimeout(() => node.remove(), 280);
    }, 4200);
  }

  function showBanner(kind, message) {
    els.banner.className = `banner banner-${kind}`;
    els.banner.textContent = message;
    els.banner.hidden = false;
  }

  /* ------------------------------- loaders ---------------------------- */

  async function loadHealth() {
    try {
      const data = await apiFetch(API.health);
      els.status.className = "status-pill is-online";
      els.statusText.textContent = `服务在线 · ${data.database || "db"} · ${data.sku_count} 个 SKU`;
    } catch (err) {
      els.status.className = "status-pill is-offline";
      els.statusText.textContent = `服务离线 · ${err.message}`;
    }
  }

  async function loadSkus() {
    try {
      const skus = await apiFetch(API.skus);
      state.skus = Array.isArray(skus) ? skus : [];
      renderSkus();
    } catch (err) {
      els.skuBody.innerHTML = `<tr><td colspan="4" class="table-empty">台账载入失败：${esc(err.message)}</td></tr>`;
      throw err;
    }
  }

  async function loadSamples() {
    try {
      const data = await apiFetch(API.samples);
      state.samples = Array.isArray(data && data.samples) ? data.samples : [];
      renderSamples();
    } catch (err) {
      els.sampleRow.innerHTML = `<span class="hint">评测样例载入失败：${esc(err.message)}</span>`;
    }
  }

  async function loadOrders(options = {}) {
    try {
      const orders = await apiFetch(API.orders);
      state.orders = Array.isArray(orders) ? orders : [];
      if (
        state.selectedId !== null &&
        !state.orders.some((o) => o.id === state.selectedId)
      ) {
        state.selectedId = null;
      }
      if (state.selectedId === null && state.orders.length > 0 && options.autoSelect) {
        state.selectedId = state.orders[0].id;
      }
      renderKpis();
      renderTabs();
      renderOrderList();
      renderDetail();
    } catch (err) {
      els.orderList.innerHTML = `<div class="empty"><strong>订单队列载入失败</strong><span>${esc(err.message)}</span></div>`;
      throw err;
    }
  }

  async function loadStats() {
    try {
      const stats = await apiFetch(API.stats);
      const amtEl = document.getElementById("kpi-approved-amount");
      if (amtEl && stats && stats.approved_total_amount !== undefined) {
        amtEl.textContent = `¥ ${String(stats.approved_total_amount)}`;
      }
    } catch (_) {}
  }

  async function loadCustomers() {
    try {
      const data = await apiFetch(API.customers);
      state.customers = Array.isArray(data) ? data : [];
      renderCustomers();
    } catch (err) {
      const tbody = document.getElementById("customer-tbody");
      if (tbody) {
        tbody.innerHTML = `<tr><td colspan="3" class="table-empty">客户台账载入失败：${esc(err.message)}</td></tr>`;
      }
    }
  }

  async function refreshAll() {
    els.refreshBtn.disabled = true;
    els.refreshBtn.textContent = "刷新中…";
    await Promise.allSettled([
      loadHealth(),
      loadStats(),
      loadSkus(),
      loadCustomers(),
      loadSamples(),
      loadOrders({ autoSelect: true }),
    ]);
    els.refreshBtn.disabled = false;
    els.refreshBtn.textContent = "刷新";
  }

  /* ------------------------------ renders ----------------------------- */

  function renderSkus() {
    const pill = document.getElementById("sku-count-pill");
    if (pill) pill.textContent = `${state.skus.length} SKUs`;
    if (!state.skus.length) {
      els.skuBody.innerHTML = '<tr><td colspan="5" class="table-empty">台账为空，请先运行 seed_data.py</td></tr>';
      return;
    }
    els.skuBody.innerHTML = state.skus
      .map((sku) => {
        const aliases = Array.isArray(sku.aliases) ? sku.aliases : [];
        const aliasHtml = aliases.length
          ? aliases.map((a) => `<span class="chip">${esc(a)}</span>`).join("")
          : '<span class="muted">—</span>';
        return `
          <tr>
            <td><span class="cell-code">${esc(sku.sku_code)}</span></td>
            <td>${esc(sku.standard_name)}</td>
            <td><div class="chips">${aliasHtml}</div></td>
            <td class="cell-price">
              ¥ ${esc(String(sku.standard_price))}
              <span class="cell-unit">/ ${esc(sku.unit)}</span>
            </td>
            <td class="num">
              <button type="button" class="btn btn-ghost btn-sm add-alias-btn" data-sku-code="${esc(sku.sku_code)}" data-sku-name="${esc(sku.standard_name)}">+ 别名</button>
            </td>
          </tr>`;
      })
      .join("");
  }

  function renderCustomers() {
    const tbody = document.getElementById("customer-tbody");
    const pill = document.getElementById("customer-count-pill");
    if (pill) pill.textContent = `${state.customers.length} Customers`;
    if (!tbody) return;
    if (!state.customers.length) {
      tbody.innerHTML = '<tr><td colspan="3" class="table-empty">暂无客户台账</td></tr>';
      return;
    }
    tbody.innerHTML = state.customers
      .map((c) => {
        const aliases = Array.isArray(c.aliases) ? c.aliases : [];
        const aliasHtml = aliases.length
          ? aliases.map((a) => `<span class="chip">${esc(a)}</span>`).join("")
          : '<span class="muted">—</span>';
        return `
          <tr>
            <td><strong>${esc(c.name)}</strong></td>
            <td><div class="chips">${aliasHtml}</div></td>
            <td class="cell-price num">¥ ${esc(String(c.credit_limit))}</td>
          </tr>`;
      })
      .join("");
  }

  function renderSamples() {
    const html = SAMPLE_LABELS.map((label) => {
      const sample = state.samples.find((s) => s.expected_label === label);
      const meta = LABEL_META[label];
      if (!sample) {
        return `<button type="button" class="chip-btn" disabled>${esc(meta.short)} · 无样本</button>`;
      }
      return `<button type="button" class="chip-btn chip-${label.toLowerCase().replace(/_/g, "-")}"
        data-label="${esc(label)}"
        title="${esc(`${sample.sample_id} · ${sample.notes || ""}`)}">${esc(meta.short)}</button>`;
    }).join("");
    els.sampleRow.innerHTML = html;
  }

  function countByStatus(status) {
    if (status === "ALL") return state.orders.length;
    return state.orders.filter((o) => o.status === status).length;
  }

  function renderKpis() {
    els.kpiTotal.textContent = String(state.orders.length);
    els.kpiInterrupted.textContent = String(countByStatus("INTERRUPTED"));
    els.kpiApproved.textContent = String(countByStatus("APPROVED"));
    els.kpiRejected.textContent = String(countByStatus("REJECTED"));
    els.queueCount.textContent = `${state.orders.length} 单`;
  }

  function renderTabs() {
    els.tabs.innerHTML = FILTERS.map((f) => {
      const active = state.filter === f.key ? " is-active" : "";
      return `<button type="button" class="tab${active}" data-filter="${esc(f.key)}" role="tab"
        aria-selected="${state.filter === f.key}">${esc(f.text)}
        <span class="tab-count">${countByStatus(f.key)}</span></button>`;
    }).join("");
  }

  function filteredOrders() {
    let list = state.filter === "ALL"
      ? state.orders
      : state.orders.filter((o) => o.status === state.filter);
    const q = (state.searchQuery || "").trim().toLowerCase();
    if (!q) return list;
    return list.filter((o) => {
      const ex = o.extracted_data || {};
      const hay = [
        String(o.id),
        o.idempotency_key || "",
        o.thread_id || "",
        o.raw_input || "",
        ex.customer_name || "",
        ex.source_file || "",
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }

  function orderSummary(order) {
    const ex = order.extracted_data || {};
    const items = Array.isArray(ex.items) ? ex.items : [];
    const customer = ex.customer_name || "未知客户";
    if (!items.length) {
      return `${customer} · ${truncate(order.raw_input, 42)}`;
    }
    const first = items[0];
    const name = first.matched_standard_name || first.sku_text || "未识别商品";
    const suffix = items.length > 1 ? ` 等 ${items.length} 项` : "";
    return `${customer} · ${name}${suffix}`;
  }

  function renderOrderList() {
    const list = filteredOrders();
    if (!list.length) {
      const isEmpty = state.orders.length === 0;
      els.orderList.innerHTML = `<div class="empty"><strong>${isEmpty ? "队列为空" : "没有符合条件的订单"}</strong>
        <span>${isEmpty ? "先在左侧提交一笔核销订单。" : "切换筛选标签查看其它状态。"}</span></div>`;
      return;
    }

    els.orderList.innerHTML = list
      .map((order) => {
        const meta = statusMeta(order.status);
        const active = order.id === state.selectedId ? " is-active" : "";
        return `
          <button type="button" class="order-row${active}" data-id="${order.id}">
            <span class="row-top">
              <span class="order-id">#${order.id}</span>
              <span class="badge ${meta.cls}">${esc(meta.text)}</span>
              <span class="order-total">${money(order.total_amount)}</span>
            </span>
            <span class="order-summary">${esc(orderSummary(order))}</span>
            <span class="order-meta">${esc(order.thread_id || "无 thread_id")} · ${esc(order.idempotency_key)}</span>
          </button>`;
      })
      .join("");
  }

  function itemsTable(items) {
    if (!items.length) {
      return '<div class="empty"><strong>未识别到商品明细</strong><span>引擎无法从原文解析出可核销的行项目。</span></div>';
    }
    const rows = items.map((item) => {
      const errors = Array.isArray(item.errors) ? item.errors : [];
      const flagged = errors.length ? ' class="is-flagged"' : "";
      const badDev = errors.some((e) => String(e).indexOf("PRICE_DEVIATION") !== -1);

      const cands = Array.isArray(item.candidates) ? item.candidates : [];
      const candHtml =
        !item.matched_standard_name && cands.length
          ? `<div class="chips" style="margin-top:4px">${cands
              .map(
                (c) =>
                  `<span class="chip" title="标准价 ¥${esc(String(c.standard_price))}/${esc(c.unit)}">推荐: ${esc(c.standard_name)} (${esc(String(c.score))}%)</span>`
              )
              .join("")}</div>`
          : "";
      const matched = item.matched_standard_name
        ? `${esc(item.matched_standard_name)}<span class="cell-sub mono">${esc(
            item.matched_sku_code || ""
          )}</span>`
        : `<span class="text-warn">未匹配标准商品</span>${candHtml}`;

      const qty =
        item.quantity === null || item.quantity === undefined
          ? '<span class="muted">—</span>'
          : `${esc(String(item.quantity))}${item.unit ? ` <span class="cell-unit">${esc(item.unit)}</span>` : ""}`;

      const dev =
        item.price_deviation_pct === null || item.price_deviation_pct === undefined
          ? '<span class="muted">—</span>'
          : `<span class="${badDev ? "is-bad" : ""}">${esc(String(item.price_deviation_pct))}%</span>`;

      return `
        <tr${flagged}>
          <td class="cell-name">${esc(item.sku_text || "(空文本)")}
            ${errors.length ? `<span class="cell-sub">${esc(String(errors.length))} 项异常</span>` : ""}
          </td>
          <td>${matched}</td>
          <td class="num">${qty}</td>
          <td class="num">${money(item.quoted_unit_price)}</td>
          <td class="num">${money(item.standard_unit_price)}</td>
          <td class="num mono">${dev}</td>
          <td class="num">${money(item.line_total)}</td>
        </tr>`;
    });

    return `
      <div class="table-wrap">
        <table class="data items" aria-label="核销明细核对">
          <thead>
            <tr>
              <th scope="col">原文商品名</th>
              <th scope="col">匹配标准商品</th>
              <th scope="col" class="num">数量</th>
              <th scope="col" class="num">客户报价</th>
              <th scope="col" class="num">标准价</th>
              <th scope="col" class="num">偏离度</th>
              <th scope="col" class="num">小计</th>
            </tr>
          </thead>
          <tbody>${rows.join("")}</tbody>
        </table>
      </div>`;
  }

  function learnAliasSection(order) {
    const items = Array.isArray((order.extracted_data || {}).items)
      ? order.extracted_data.items
      : [];
    const unmatched = items.filter((it) => !it.matched_sku_code && (it.sku_text || "").trim());
    if (!unmatched.length || !state.skus.length) return "";

    const rows = unmatched
      .map((it, idx) => {
        const cands = Array.isArray(it.candidates) ? it.candidates : [];
        const topCode = cands.length ? cands[0].sku_code : state.skus[0].sku_code;
        const options = state.skus
          .map((s) => {
            const cMatch = cands.find((c) => c.sku_code === s.sku_code);
            const suffix = cMatch ? `（推荐相似度 ${cMatch.score}%）` : "";
            const selected = s.sku_code === topCode ? " selected" : "";
            return `<option value="${esc(s.sku_code)}"${selected}>${esc(s.standard_name)} [${esc(s.sku_code)}]${suffix}</option>`;
          })
          .join("");
        return `
          <div class="learn-alias-row" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:6px;">
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;font-size:13px;">
              <input type="checkbox" class="learn-alias-check" data-alias="${esc(it.sku_text.trim())}" ${cands.length ? "checked" : ""}>
              <span>将「<strong>${esc(it.sku_text.trim())}</strong>」加入别名库 →</span>
            </label>
            <select class="learn-alias-select" data-idx="${idx}" style="padding:5px 8px;border:1px solid var(--border);border-radius:6px;background:#fff;font-size:12px;">
              ${options}
            </select>
          </div>`;
      })
      .join("");

    return `
      <div class="field" style="background:#f8fafc;border:1px dashed #6366f1;border-radius:10px;padding:10px 12px;">
        <span class="field-label" style="color:#4338ca;font-weight:600;">数据飞轮 · 反哺标准商品别名库（仅审批通过时生效）</span>
        ${rows}
        <span class="hint">勾选后，该口语/错别字将自动写入 SQLite 台账，下次同款下单直接自动放行</span>
      </div>`;
  }

  function decisionForm(order) {
    const id = order.id;
    return `
      <section class="decision">
        <div class="section-head">
          <h3>人工审批决策区</h3>
          <span class="badge badge-interrupted">HITL 断点挂起</span>
        </div>
        <p class="section-note">
          该单据已被判定为 ${labelChip(
            (order.extracted_data || {}).predicted_label
          )}，工作流通过 <code>interrupt()</code> 挂起并保留 <code>thread_id</code>。
          提交裁决后将调用 <code>POST /api/orders/${id}/decision</code> 从断点恢复流程。
        </p>
        <form class="decision-form" data-order-id="${id}">
          ${learnAliasSection(order)}
          <div class="field-row">
            <div class="field">
              <label for="reviewer-${id}">审批人</label>
              <input type="text" id="reviewer-${id}" name="reviewer" value="张财务" maxlength="64" required>
            </div>
            <div class="field">
              <label for="adjusted-${id}">修正总金额（可选）</label>
              <input type="text" id="adjusted-${id}" name="adjusted" inputmode="decimal"
                placeholder="如 1234.50，留空则沿用引擎计算值" autocomplete="off">
              <span class="hint">纯字符串透传后端 Decimal，前端不做浮点运算</span>
            </div>
          </div>
          <div class="field">
            <label for="comment-${id}">审批备注</label>
            <textarea id="comment-${id}" name="comment" rows="2" maxlength="500"
              placeholder="记录改价原因、与客户确认结果或驳回理由"></textarea>
          </div>
          <div class="decision-actions">
            ${
              getCurrentRole() === "REVIEWER"
                ? `<button type="submit" class="btn btn-success" data-action="APPROVE">审批通过（断点恢复）</button>
                   <button type="submit" class="btn btn-danger" data-action="REJECT">驳回订单</button>`
                : `<div style="width:100%;padding:9px 12px;border-radius:8px;background:#fef3c7;color:#92400e;font-size:13px;">
                     当前为 <strong>业务录入员（OPERATOR）</strong> 视角，无权审批；请切换顶部角色为「财务审批人（REVIEWER）」后再操作。
                   </div>`
            }
          </div>
        </form>
      </section>`;
  }

  function decisionRecord(order) {
    const hd = (order.extracted_data || {}).human_decision;
    if (!hd) return "";
    const approved = hd.action === "APPROVE";
    const meta = statusMeta(order.status);
    return `
      <section class="decision-record">
        <div class="section-head">
          <h3>人工审批留痕</h3>
          <span class="badge ${approved ? "badge-approved" : "badge-rejected"}">
            ${approved ? "APPROVE · 审批通过" : "REJECT · 驳回"}
          </span>
        </div>
        <dl class="kv-grid">
          <div class="kv"><dt>审批人</dt><dd>${esc(hd.reviewer || "—")}</dd></div>
          <div class="kv"><dt>裁决动作</dt><dd class="mono">${esc(hd.action || "—")}</dd></div>
          <div class="kv"><dt>修正总金额</dt><dd>${money(hd.adjusted_total_amount)}</dd></div>
          <div class="kv"><dt>裁决后状态</dt><dd><span class="badge ${meta.cls}">${esc(meta.text)}</span></dd></div>
          <div class="kv"><dt>订单总金额</dt><dd>${money(order.total_amount)}</dd></div>
          <div class="kv"><dt>thread_id</dt><dd class="mono">${esc(order.thread_id || "—")}</dd></div>
          <div class="kv kv--wide"><dt>审批备注</dt><dd>${hd.comment ? esc(hd.comment) : '<span class="muted">无</span>'}</dd></div>
          ${
            Array.isArray(hd.learned_aliases) && hd.learned_aliases.length
              ? `<div class="kv kv--wide"><dt>数据飞轮 · 已反哺别名</dt><dd><div class="chips">${hd.learned_aliases
                  .map(
                    (a) =>
                      `<span class="chip">${esc(a.alias)} → ${esc(a.standard_name)} (${esc(a.sku_code)})</span>`
                  )
                  .join("")}</div></dd></div>`
              : ""
          }
        </dl>
      </section>`;
  }

  function renderDetail() {
    const order = state.orders.find((o) => o.id === state.selectedId);
    if (!order) {
      els.detail.innerHTML = `
        <div class="empty">
          <strong>尚未选择订单</strong>
          <span>在队列中点击任意一笔订单，查看核销明细并发起人工审批。</span>
        </div>`;
      return;
    }

    const ex = order.extracted_data || {};
    const items = Array.isArray(ex.items) ? ex.items : [];
    const errors = Array.isArray(order.validation_errors) ? order.validation_errors : [];
    const meta = statusMeta(order.status);

    const errorsHtml = errors.length
      ? `<div class="alert-danger">
           <div class="alert-title">核销校验异常 <span class="count">${errors.length}</span></div>
           <ul>${errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>
         </div>`
      : "";

    const engineLabelMap = {
      rule: "规则引擎",
      api: "LLM API",
    };
    const engineBadge = ex.extractor_mode
      ? `<span class="badge badge-engine">${esc(engineLabelMap[ex.extractor_mode] || ex.extractor_mode)}</span>`
      : "";
    const fileBadge = ex.source_file
      ? `<span class="chip" title="解析引擎：${esc(ex.parser_engine || "")}">文件: ${esc(ex.source_file)}</span>`
      : "";
    const voidBtn =
      getCurrentRole() === "REVIEWER" && order.status !== "VOIDED"
        ? `<button type="button" class="btn-danger-ghost void-order-btn" data-order-id="${order.id}" title="财务合规软作废（标记 VOIDED 并记入审计日志）">软作废</button>`
        : "";

    els.detail.innerHTML = `
      <div class="detail-head">
        <div>
          <div class="detail-title-row">
            <h3>#${order.id}</h3>
            <span class="badge ${meta.cls}">${esc(meta.text)}</span>
            ${engineBadge}
            ${fileBadge}
          </div>
          <div class="detail-sub">
            客户：${esc(ex.customer_name || "未识别")} · 创建于 ${fmtTime(order.created_at)}
          </div>
        </div>
        <div class="head-actions">
          <div class="total-box">
            <span class="total-label">订单总金额</span>
            <span class="total-value">${money(order.total_amount)}</span>
          </div>
          ${voidBtn}
        </div>
      </div>

      <div class="raw-block">
        <div class="raw-label">原始微信内容</div>
        <pre class="raw-text">${esc(order.raw_input)}</pre>
      </div>

      <div class="meta-grid">
        <div class="meta-item">
          <span class="meta-label">客户名</span>
          <span class="meta-value">${esc(ex.customer_name || "未识别")}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">预测标签</span>
          <span class="meta-value">${labelChip(ex.predicted_label)}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">引擎计算总价 computed_total</span>
          <span class="meta-value">${money(ex.computed_total)}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">客户自报总价 stated_total</span>
          <span class="meta-value">${money(ex.stated_total)}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">thread_id</span>
          <span class="meta-value mono" title="${esc(order.thread_id || "")}">${esc(order.thread_id || "—")}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">idempotency_key</span>
          <span class="meta-value mono" title="${esc(order.idempotency_key)}">${esc(order.idempotency_key)}</span>
        </div>
      </div>

      <section>
        <div class="section-head">
          <h3>明细核对</h3>
          <span class="queue-count">${items.length} 行</span>
        </div>
        ${itemsTable(items)}
      </section>

      ${errorsHtml}
      ${order.status === "INTERRUPTED" ? decisionForm(order) : ""}
      ${decisionRecord(order)}
      <section class="audit-section" id="audit-timeline-box">
        <div class="section-head">
          <h3>不可篡改审计时间线（Audit Timeline）</h3>
          <span class="queue-count" id="audit-count">载入中…</span>
        </div>
        <div id="audit-timeline-body" class="muted" style="font-size:12px;margin-top:6px;">正在读取审计日志…</div>
      </section>
    `;
    loadAuditTimeline(order.id);
  }

  async function loadAuditTimeline(orderId) {
    const body = document.getElementById("audit-timeline-body");
    const countEl = document.getElementById("audit-count");
    if (!body) return;
    try {
      const logs = await apiFetch(API.auditLogs(orderId));
      if (state.selectedId !== orderId) return;
      if (countEl) countEl.textContent = `${logs.length} 条记录`;
      if (!logs.length) {
        body.innerHTML = '<span class="muted">历史订单暂无审计记录（新提交/审批/作废操作将自动留痕）</span>';
        return;
      }
      const actionLabels = {
        ORDER_AUTO_APPROVED: "自动核销放行",
        ORDER_INTERRUPTED: "异常拦截挂起",
        HUMAN_APPROVED: "人工审批通过",
        HUMAN_REJECTED: "人工审批驳回",
        ALIAS_LEARNED: "飞轮反哺别名",
        ORDER_VOIDED: "财务合规软作废",
      };
      body.innerHTML = `<ol class="audit-timeline">${logs
        .map((log) => {
          const cls =
            log.action === "ORDER_VOIDED"
              ? " is-void"
              : log.action === "HUMAN_APPROVED" || log.action === "ORDER_AUTO_APPROVED"
              ? " is-approved"
              : log.action === "ORDER_INTERRUPTED"
              ? " is-interrupted"
              : "";
          const statusChange =
            log.before_status || log.after_status
              ? `${esc(log.before_status || "—")} → ${esc(log.after_status || "—")}`
              : "";
          const amtChange =
            log.after_amount !== null && log.after_amount !== undefined
              ? ` · 金额 ¥${esc(String(log.after_amount))}`
              : "";
          return `
            <li class="audit-item${cls}">
              <div class="audit-head">
                <span class="audit-action">${esc(actionLabels[log.action] || log.action)}</span>
                <span class="audit-meta">${esc(log.actor)} · ${fmtTime(log.created_at)}</span>
              </div>
              <div class="audit-detail">
                <span class="mono">${statusChange}${amtChange}</span>
                ${log.detail ? ` — ${esc(log.detail)}` : ""}
              </div>
            </li>`;
        })
        .join("")}</ol>`;
    } catch (err) {
      if (countEl) countEl.textContent = "加载失败";
      body.innerHTML = `<span class="muted">审计日志加载失败：${esc(err.message)}</span>`;
    }
  }

  /* ------------------------------ actions ----------------------------- */

  function updateRawCount() {
    els.rawCount.textContent = `${els.rawInput.value.length} 字`;
  }

  function setKey(value) {
    els.keyInput.value = value;
  }

  function applySample(label) {
    const bucket = state.samples.filter((s) => s.expected_label === label);
    if (!bucket.length) {
      toast(`没有可用的 ${label} 样例`, "warn");
      return;
    }
    const cursor = state.sampleCursor[label] || 0;
    const sample = bucket[cursor % bucket.length];
    state.sampleCursor[label] = (cursor + 1) % bucket.length;

    els.rawInput.value = sample.raw_input;
    updateRawCount();
    setKey(generateKey());
    showBanner(
      "info",
      `已填入 ${LABEL_META[label].short} 样例 ${sample.sample_id}（第 ${(cursor % bucket.length) + 1}/${bucket.length} 条 · ${sample.customer_name}），并生成新的幂等键。`
    );
    els.rawInput.focus();
  }

  function setSubmitting(busy) {
    state.submitting = busy;
    els.submitBtn.disabled = busy;
    els.submitBtn.textContent = busy ? "正在核销…" : "提交 AI 核销";
  }

  async function submitReconcile() {
    if (state.submitting) return;

    const rawInput = els.rawInput.value.trim();
    const key = els.keyInput.value.trim();

    if (!rawInput) {
      showBanner("error", "请先粘贴微信下单文本，或点击上方样例一键填入。");
      els.rawInput.focus();
      return;
    }
    if (!key) {
      showBanner("error", "幂等键不能为空，请点击「换一个」生成。");
      els.keyInput.focus();
      return;
    }

    const existed = state.orders.some((o) => o.idempotency_key === key);

    setSubmitting(true);
    try {
      const modeEl = document.getElementById("extractor-mode");
      const extractorMode = modeEl ? modeEl.value : "rule";

      const order = await apiFetch(API.reconcile, {
        method: "POST",
        body: JSON.stringify({
          idempotency_key: key,
          raw_input: rawInput,
          extractor_mode: extractorMode,
        }),
      });

      await Promise.all([loadOrders(), loadStats()]);
      revealOrder(order.id);

      const meta = statusMeta(order.status);
      showBanner(
        "success",
        existed
          ? `幂等命中：该幂等键已存在，直接返回订单 #${order.id}（状态「${meta.text}」），未重复入库。`
          : `核销完成：订单 #${order.id} 已入库，状态「${meta.text}」，总金额 ${plainMoney(order.total_amount)}。`
      );
      toast(
        order.status === "INTERRUPTED"
          ? `订单 #${order.id} 已挂起，等待人工审批`
          : `订单 #${order.id} 已入库：${meta.text}`,
        order.status === "INTERRUPTED" ? "warn" : "success"
      );

      els.rawInput.value = "";
      updateRawCount();
      setKey(generateKey());
    } catch (err) {
      showBanner("error", `核销失败：${err.message}`);
      toast(`核销失败：${err.message}`, "error");
    } finally {
      setSubmitting(false);
    }
  }

  async function submitDecision(form, action) {
    if (state.deciding) return;

    const orderId = Number(form.dataset.orderId);
    const reviewer = String((form.elements.namedItem("reviewer") || {}).value || "").trim();
    const comment = String((form.elements.namedItem("comment") || {}).value || "").trim();
    const adjustedRaw = String((form.elements.namedItem("adjusted") || {}).value || "").trim();

    if (!reviewer) {
      toast("请填写审批人", "error");
      form.elements.namedItem("reviewer").focus();
      return;
    }
    if (adjustedRaw && !/^\d+(\.\d{1,2})?$/.test(adjustedRaw)) {
      toast("修正总金额格式不正确：只接受非负数值，最多两位小数", "error");
      form.elements.namedItem("adjusted").focus();
      return;
    }

    state.deciding = true;
    const buttons = form.querySelectorAll("button[type='submit']");
    buttons.forEach((b) => {
      b.disabled = true;
    });

    const learnAliases = [];
    if (action === "APPROVE") {
      form.querySelectorAll(".learn-alias-row").forEach((row) => {
        const cb = row.querySelector(".learn-alias-check");
        const sel = row.querySelector(".learn-alias-select");
        if (cb && cb.checked && sel && sel.value) {
          learnAliases.push({
            alias: cb.dataset.alias,
            sku_code: sel.value,
          });
        }
      });
    }

    try {
      const updated = await apiFetch(API.decision(orderId), {
        method: "POST",
        body: JSON.stringify({
          action,
          reviewer,
          comment: comment || null,
          adjusted_total_amount: adjustedRaw || null,
          learn_aliases: learnAliases,
        }),
      });

      await Promise.all([loadOrders(), loadSkus(), loadStats()]);
      revealOrder(updated.id);

      const meta = statusMeta(updated.status);
      toast(
        action === "APPROVE"
          ? `订单 #${updated.id} 审批通过，工作流断点已恢复（总金额 ${plainMoney(updated.total_amount)}）`
          : `订单 #${updated.id} 已驳回`,
        action === "APPROVE" ? "success" : "info"
      );
      showBanner(
        action === "APPROVE" ? "success" : "info",
        `人工裁决已提交：订单 #${updated.id} 当前状态「${meta.text}」。`
      );
    } catch (err) {
      toast(`审批提交失败：${err.message}`, "error");
      buttons.forEach((b) => {
        b.disabled = false;
      });
    } finally {
      state.deciding = false;
    }
  }

  function revealOrder(id) {
    const order = state.orders.find((o) => o.id === id);
    if (!order) return;
    // 若当前筛选会隐藏该订单，自动切回「全部」
    if (state.filter !== "ALL" && order.status !== state.filter) {
      state.filter = "ALL";
      renderTabs();
      renderOrderList();
    }
    state.selectedId = id;
    renderOrderList();
    renderDetail();

    if (window.matchMedia("(max-width: 1180px)").matches) {
      els.detail.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  /* ------------------------------- events ----------------------------- */

  function bindEvents() {
    els.refreshBtn.addEventListener("click", refreshAll);

    els.newKeyBtn.addEventListener("click", () => {
      setKey(generateKey());
      toast("已生成新的幂等键", "info");
    });

    els.submitBtn.addEventListener("click", submitReconcile);
    els.rawInput.addEventListener("input", updateRawCount);

    els.rawInput.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        submitReconcile();
      }
    });

    els.sampleRow.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-label]");
      if (!btn) return;
      applySample(btn.dataset.label);
    });

    els.tabs.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-filter]");
      if (!btn) return;
      state.filter = btn.dataset.filter;
      renderTabs();
      renderOrderList();
    });

    els.orderList.addEventListener("click", (e) => {
      const row = e.target.closest("button[data-id]");
      if (!row) return;
      state.selectedId = Number(row.dataset.id);
      renderOrderList();
      renderDetail();
    });

    els.detail.addEventListener("submit", (e) => {
      const form = e.target.closest("form.decision-form");
      if (!form) return;
      e.preventDefault();
      const action = (e.submitter && e.submitter.dataset.action) || "APPROVE";
      submitDecision(form, action);
    });

    bindUploadEvents();
    bindEvalLabEvents();
    bindRoleAndExportEvents();
    bindPolishInteractions();
  }

  function switchView(viewName) {
    state.activeView = viewName;
    document.querySelectorAll("#main-nav .nav-pill").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.view === viewName);
    });
    const map = {
      workbench: document.getElementById("view-workbench"),
      catalog: document.getElementById("view-catalog"),
      eval: document.getElementById("view-eval"),
    };
    Object.keys(map).forEach((k) => {
      if (map[k]) map[k].hidden = k !== viewName;
    });
  }

  function bindPolishInteractions() {
    // 1. 顶部三视图切换
    const nav = document.getElementById("main-nav");
    if (nav) {
      nav.addEventListener("click", (e) => {
        const btn = e.target.closest("button[data-view]");
        if (!btn) return;
        switchView(btn.dataset.view);
      });
    }

    // 2. KPI 卡片点击筛选并切回审批台
    document.querySelectorAll("[data-kpi-filter]").forEach((card) => {
      card.addEventListener("click", () => {
        state.filter = card.dataset.kpiFilter || "ALL";
        switchView("workbench");
        renderTabs();
        renderOrderList();
      });
    });

    // 3. 订单搜索框实时过滤
    const searchInput = document.getElementById("order-search");
    if (searchInput) {
      searchInput.addEventListener("input", () => {
        state.searchQuery = searchInput.value;
        renderOrderList();
      });
    }

    // 4. 文本框 Ctrl + Enter 快捷提交
    if (els.rawInput) {
      els.rawInput.addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
          e.preventDefault();
          submitReconcile();
        }
      });
    }

    // 5. 订单详情财务合规软作废按钮
    els.detail.addEventListener("click", async (e) => {
      const btn = e.target.closest(".void-order-btn");
      if (!btn) return;
      const orderId = Number(btn.dataset.orderId);
      const reason = window.prompt(
        `请输入订单 #${orderId} 的作废原因（财务系统严禁物理删除，将标记为 VOIDED 并记入审计日志）：`,
        "客户取消或测试单作废"
      );
      if (reason === null) return;
      btn.disabled = true;
      try {
        await apiFetch(API.voidOrder(orderId), {
          method: "POST",
          body: JSON.stringify({
            actor: "张财务",
            reason: reason.trim() || "财务手工软作废",
          }),
        });
        toast(`订单 #${orderId} 已软作废（VOIDED），并写入审计日志`, "info");
        await Promise.all([loadOrders(), loadStats()]);
        revealOrder(orderId);
      } catch (err) {
        toast(`软作废失败：${err.message}`, "error");
        btn.disabled = false;
      }
    });

    // 6. 台账手动添加别名按钮
    if (els.skuBody) {
      els.skuBody.addEventListener("click", async (e) => {
        const btn = e.target.closest(".add-alias-btn");
        if (!btn) return;
        const code = btn.dataset.skuCode;
        const name = btn.dataset.skuName;
        const alias = window.prompt(`为「${name} (${code})」新增口语别名：`);
        if (!alias || !alias.trim()) return;
        try {
          await apiFetch(API.skuAlias(code), {
            method: "POST",
            body: JSON.stringify({ alias: alias.trim() }),
          });
          toast(`已为 ${code} 添加别名「${alias.trim()}」`, "success");
          await loadSkus();
        } catch (err) {
          toast(`添加别名失败：${err.message}`, "error");
        }
      });
    }
  }

  function bindRoleAndExportEvents() {
    const roleSel = document.getElementById("role-select");
    const exportBtn = document.getElementById("export-csv-btn");

    function syncRoleUI() {
      const isReviewer = getCurrentRole() === "REVIEWER";
      if (exportBtn) {
        exportBtn.title = isReviewer
          ? "导出当前筛选状态的财务对账单 CSV（兼容 Excel 中文）"
          : "仅财务审批人（REVIEWER）可导出对账单";
      }
      renderDetail();
    }

    if (roleSel) {
      roleSel.addEventListener("change", () => {
        syncRoleUI();
        toast(
          getCurrentRole() === "REVIEWER"
            ? "已切换为：财务审批人（REVIEWER）"
            : "已切换为：业务录入员（OPERATOR，审批与导出受限）",
          "info"
        );
      });
    }

    if (exportBtn) {
      exportBtn.addEventListener("click", async () => {
        const statusParam = state.filter === "ALL" ? "ALL" : state.filter;
        exportBtn.disabled = true;
        const origText = exportBtn.textContent;
        exportBtn.textContent = "导出中…";
        try {
          const resp = await fetch(`/api/orders/export?status=${encodeURIComponent(statusParam)}`, {
            headers: { "X-User-Role": getCurrentRole() },
          });
          if (!resp.ok) {
            let detail = `HTTP ${resp.status}`;
            try {
              const errData = await resp.json();
              if (errData && errData.detail) detail = errData.detail;
            } catch (_) {}
            throw new Error(`${resp.status} · ${detail}`);
          }
          const blob = await resp.blob();
          const url = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = url;
          a.download = `reconciliation_orders_${statusParam.toLowerCase()}.csv`;
          document.body.appendChild(a);
          a.click();
          a.remove();
          URL.revokeObjectURL(url);
          toast(`已导出对账单 CSV（筛选：${statusParam}）`, "success");
        } catch (err) {
          toast(`导出失败：${err.message}`, "error");
        } finally {
          exportBtn.disabled = false;
          exportBtn.textContent = origText;
        }
      });
    }
  }

  function renderEvalCard(container, title, data) {
    const labels = ["NORMAL", "MATH_ERROR", "PRICE_DEVIATION", "MISSING_OR_TYPO"];
    const pctNum = Math.round(Number(data.accuracy) * 10000) / 100;

    const barsHtml = labels
      .map((lbl) => {
        const b = (data.by_label && data.by_label[lbl]) || { total: 0, correct: 0, accuracy: "0" };
        const p = Math.round(Number(b.accuracy) * 100);
        return `
          <div style="margin-top:8px;">
            <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px;">
              <span class="mono">${esc(lbl)}</span>
              <span class="mono">${b.correct}/${b.total} (${p}%)</span>
            </div>
            <div style="height:7px;background:#e2e8f0;border-radius:999px;overflow:hidden;">
              <div style="height:100%;width:${p}%;background:${p === 100 ? "#10b981" : "#6366f1"};border-radius:999px;"></div>
            </div>
          </div>`;
      })
      .join("");

    const cm = data.confusion_matrix || {};
    const cmRows = labels
      .map((exp) => {
        const row = cm[exp] || {};
        const cells = labels
          .map((pred) => {
            const val = Number(row[pred] || 0);
            const isDiag = exp === pred;
            const bg = val === 0 ? "#f8fafc" : isDiag ? "#dcfce7" : "#fee2e2";
            const color = val === 0 ? "#94a3b8" : isDiag ? "#166534" : "#991b1b";
            return `<td class="num mono" style="background:${bg};color:${color};font-weight:${val ? "700" : "400"};text-align:center;">${val}</td>`;
          })
          .join("");
        return `<tr><td class="mono" style="font-size:11px;">${esc(exp)}</td>${cells}</tr>`;
      })
      .join("");

    const mis = Array.isArray(data.misclassified) ? data.misclassified : [];
    const misHtml = mis.length
      ? `<div class="alert-danger" style="margin-top:12px;">
           <div class="alert-title">误判样本 <span class="count">${mis.length}</span></div>
           <ul>${mis
             .map(
               (m) =>
                 `<li><strong class="mono">${esc(m.sample_id)}</strong>：期望 <code>${esc(m.expected_label)}</code> → 预测 <code>${esc(m.predicted_label)}</code></li>`
             )
             .join("")}</ul>
         </div>`
      : `<div style="margin-top:12px;padding:8px 12px;border-radius:8px;background:#ecfdf5;color:#065f46;font-size:13px;font-weight:600;">0 误判 · 全部命中！</div>`;

    container.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:10px;">
        <h3 style="margin:0;font-size:15px;">${esc(title)}</h3>
        <span class="mono" style="font-size:22px;font-weight:700;color:${pctNum === 100 ? "#059669" : "#4f46e5"};">${pctNum}%</span>
      </div>
      <div style="display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:#475569;margin-bottom:10px;">
        <span>命中：<strong class="mono">${data.correct}/${data.total}</strong></span>
        <span>总耗时：<strong class="mono">${data.total_duration_ms} ms</strong></span>
        <span>平均单条：<strong class="mono">${data.avg_latency_ms} ms</strong></span>
      </div>
      ${barsHtml}
      <div style="margin-top:14px;">
        <div style="font-size:12px;font-weight:600;color:#475569;margin-bottom:6px;">4×4 混淆矩阵（行=真实标签，列=预测标签）</div>
        <div class="table-wrap">
          <table class="data" style="font-size:11px;">
            <thead>
              <tr>
                <th>真实 \\ 预测</th>
                <th style="text-align:center;">NORM</th>
                <th style="text-align:center;">MATH</th>
                <th style="text-align:center;">PRICE</th>
                <th style="text-align:center;">TYPO</th>
              </tr>
            </thead>
            <tbody>${cmRows}</tbody>
          </table>
        </div>
      </div>
      ${misHtml}
    `;
  }

  function bindEvalLabEvents() {
    const ruleBtn = document.getElementById("run-eval-rule-btn");
    const llmBtn = document.getElementById("run-eval-llm-btn");
    const limitSel = document.getElementById("eval-limit-select");
    const ruleCard = document.getElementById("eval-card-rule");
    const llmCard = document.getElementById("eval-card-llm");
    if (!ruleBtn || !llmBtn) return;

    async function runEval(mode, limit, btn, card, title) {
      const origText = btn.textContent;
      btn.disabled = true;
      btn.textContent = mode === "rule" ? "评测中…" : `大模型评测 ${limit} 条中…`;
      card.innerHTML = `<div class="empty"><strong>正在运行 ${esc(title)}（${limit} 条）…</strong><span>${mode === "api" ? "大模型 API 逐条抽取中，请稍候" : "毫秒级计算中"}</span></div>`;
      try {
        const data = await apiFetch("/api/evals/run", {
          method: "POST",
          body: JSON.stringify({ mode, limit }),
        });
        renderEvalCard(card, title, data);
        toast(`${title} 完成：${data.correct}/${data.total}（平均 ${data.avg_latency_ms}ms/条）`, "success");
      } catch (err) {
        card.innerHTML = `<div class="empty"><strong>评测失败</strong><span>${esc(err.message)}</span></div>`;
        toast(`评测失败：${err.message}`, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = origText;
      }
    }

    ruleBtn.addEventListener("click", () => {
      runEval("rule", 50, ruleBtn, ruleCard, "规则引擎评测（rule）");
    });
    llmBtn.addEventListener("click", () => {
      const limit = Number((limitSel && limitSel.value) || 8);
      runEval("api", limit, llmBtn, llmCard, `大模型 API 评测（${limit} 条）`);
    });
  }

  function bindUploadEvents() {
    const dropzone = document.getElementById("upload-dropzone");
    const fileInput = document.getElementById("doc-file-input");
    const label = document.getElementById("upload-label");
    const actions = document.getElementById("upload-actions");
    const parseBtn = document.getElementById("parse-file-btn");
    const reconcileBtn = document.getElementById("reconcile-file-btn");
    if (!dropzone || !fileInput) return;

    let selectedFile = null;

    function setSelectedFile(file) {
      selectedFile = file || null;
      if (!selectedFile) {
        label.textContent = "点击选择或拖拽 PDF / 图片到这里";
        actions.hidden = true;
        return;
      }
      const kb = Math.max(1, Math.round(selectedFile.size / 1024));
      label.innerHTML = `已选文件：<strong>${esc(selectedFile.name)}</strong> (${kb} KB)`;
      actions.hidden = false;
    }

    dropzone.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      fileInput.click();
    });
    fileInput.addEventListener("change", () => {
      setSelectedFile(fileInput.files && fileInput.files[0]);
    });
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.style.borderColor = "#4f46e5";
    });
    dropzone.addEventListener("dragleave", () => {
      dropzone.style.borderColor = "#94a3b8";
    });
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.style.borderColor = "#94a3b8";
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) setSelectedFile(file);
    });

    parseBtn.addEventListener("click", async () => {
      if (!selectedFile) return;
      parseBtn.disabled = true;
      reconcileBtn.disabled = true;
      parseBtn.textContent = "解析中…";
      try {
        const fd = new FormData();
        fd.append("file", selectedFile);
        const resp = await fetch("/api/documents/parse", { method: "POST", body: fd });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
        els.rawInput.value = data.extracted_text || "";
        updateRawCount();
        showBanner("info", `已通过 ${data.parser_engine} 提取「${data.filename}」文字，请核对后点击「提交 AI 核销」。`);
        toast(`文件解析完成（${data.parser_engine}）`, "success");
      } catch (err) {
        showBanner("error", `文件解析失败：${err.message}`);
        toast(`文件解析失败：${err.message}`, "error");
      } finally {
        parseBtn.disabled = false;
        reconcileBtn.disabled = false;
        parseBtn.textContent = "解析并填入文本框";
      }
    });

    reconcileBtn.addEventListener("click", async () => {
      if (!selectedFile) return;
      const key = els.keyInput.value.trim() || generateKey();
      const modeEl = document.getElementById("extractor-mode");
      const extractorMode = modeEl ? modeEl.value : "rule";

      parseBtn.disabled = true;
      reconcileBtn.disabled = true;
      reconcileBtn.textContent = "上传核销中…";
      try {
        const fd = new FormData();
        fd.append("file", selectedFile);
        fd.append("idempotency_key", key);
        fd.append("extractor_mode", extractorMode);
        const resp = await fetch("/api/orders/reconcile-file", { method: "POST", body: fd });
        const order = await resp.json();
        if (!resp.ok) throw new Error(order.detail || `HTTP ${resp.status}`);

        await loadOrders();
        revealOrder(order.id);
        const meta = statusMeta(order.status);
        showBanner("success", `单据「${selectedFile.name}」核销完成：订单 #${order.id}，状态「${meta.text}」，总金额 ${plainMoney(order.total_amount)}。`);
        toast(
          order.status === "INTERRUPTED"
            ? `单据 #${order.id} 已挂起，等待人工审批`
            : `单据 #${order.id} 已入库：${meta.text}`,
          order.status === "INTERRUPTED" ? "warn" : "success"
        );
        setSelectedFile(null);
        fileInput.value = "";
        setKey(generateKey());
      } catch (err) {
        showBanner("error", `文件核销失败：${err.message}`);
        toast(`文件核销失败：${err.message}`, "error");
      } finally {
        parseBtn.disabled = false;
        reconcileBtn.disabled = false;
        reconcileBtn.textContent = "一键上传并核销";
      }
    });
  }

  /* -------------------------------- init ------------------------------ */

  function boot() {
    els.status = document.getElementById("service-status");
    els.statusText = document.getElementById("service-status-text");
    els.refreshBtn = document.getElementById("refresh-btn");
    els.kpiTotal = document.getElementById("kpi-total");
    els.kpiInterrupted = document.getElementById("kpi-interrupted");
    els.kpiApproved = document.getElementById("kpi-approved");
    els.kpiRejected = document.getElementById("kpi-rejected");
    els.sampleRow = document.getElementById("sample-row");
    els.rawInput = document.getElementById("raw-input");
    els.rawCount = document.getElementById("raw-count");
    els.keyInput = document.getElementById("idempotency-key");
    els.newKeyBtn = document.getElementById("new-key-btn");
    els.submitBtn = document.getElementById("submit-btn");
    els.banner = document.getElementById("submit-banner");
    els.skuBody = document.getElementById("sku-tbody");
    els.queueCount = document.getElementById("queue-count");
    els.tabs = document.getElementById("status-tabs");
    els.orderList = document.getElementById("order-list");
    els.detail = document.getElementById("detail");
    els.toastStack = document.getElementById("toast-stack");

    setKey(generateKey());
    updateRawCount();
    bindEvents();

    if (state.booted) return;
    state.booted = true;
    refreshAll();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    boot();
  }
})();
