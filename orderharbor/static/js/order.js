document.addEventListener("DOMContentLoaded", function () {
    const lib = window.ProductLib;
    const form = document.getElementById("order-create-form");
    if (!lib || !form) return;

    const body = document.getElementById("order-table-body");
    const productSelect = document.getElementById("order-product-id");
    const orderCount = document.getElementById("order-count");
    const filter = document.getElementById("order-state-filter");
    const refresh = document.getElementById("order-refresh");
    const states = ["待处理", "已确认", "已取消"];
    const stateStyles = ["is-warning", "is-success", "is-danger"];
    let orders = [];
    let total = 0;

    function addCell(row, text, className, caption) {
        const cell = row.insertCell();
        cell.textContent = text;
        if (className) cell.className = className;
        if (caption) {
            const label = document.createElement("span");
            label.className = "cell-caption";
            label.setAttribute("aria-hidden", "true");
            label.textContent = caption;
            cell.prepend(label);
        }
        return cell;
    }

    function actionButton(text, handler, className = "") {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "action-btn " + className;
        button.textContent = text;
        button.addEventListener("click", handler);
        return button;
    }

    function renderOrders() {
        const displayed = orders.filter((order) => filter.value === "all" || String(order.orderStatus) === filter.value);
        body.replaceChildren();
        orderCount.textContent = "显示 " + displayed.length + " / " + total + " 条订单";
        if (!displayed.length) {
            const cell = addCell(body.insertRow(), orders.length ? "没有符合此状态的订单。" : "还没有订单。", "empty-state");
            cell.colSpan = 5;
            return;
        }
        for (const order of displayed) {
            const row = body.insertRow();
            addCell(row, "#" + order.id, "order-code", "订单编号");
            addCell(row, "#" + order.productId, "order-code", "商品编号");
            addCell(row, order.quantity, "", "数量");
            const chip = document.createElement("span");
            chip.className = "state-chip " + (stateStyles[order.orderStatus] || "");
            chip.textContent = states[order.orderStatus] || "未知";
            row.insertCell().appendChild(chip);
            const actions = row.insertCell();
            actions.className = "nowrap-col";
            if (order.orderStatus !== 0) {
                actions.textContent = "—";
                continue;
            }
            actions.appendChild(actionButton("确认", () => changeOrder(order.id, false)));
            actions.appendChild(actionButton("取消", () => changeOrder(order.id, true), "danger-btn"));
        }
    }

    async function loadOrders() {
        if (!lib.getToken()) return;
        refresh.disabled = true;
        try {
            const response = await lib.requestJSON("/order/list?page=1&pageSize=50");
            if (!response.success) throw new Error(response.message || "订单加载失败");
            orders = response.data.items || [];
            total = response.data.total;
            filter.disabled = false;
            renderOrders();
        } catch (error) {
            lib.setMessage("order-list-message", error.message || "订单加载失败。", "error");
        } finally {
            refresh.disabled = false;
        }
    }

    async function loadProducts() {
        if (!lib.getToken()) return;
        try {
            const response = await lib.requestJSON("/product/list?page=1&pageSize=100");
            if (!response.success) throw new Error(response.message || "商品加载失败");
            const selected = productSelect.value;
            productSelect.replaceChildren(new Option("请选择商品", ""));
            for (const product of response.data.items) {
                const option = new Option(product.productName + "（库存 " + product.productNum + "）", product.id);
                option.disabled = product.productNum <= 0;
                productSelect.add(option);
            }
            if ([...productSelect.options].some((option) => option.value === selected && !option.disabled)) {
                productSelect.value = selected;
            }
        } catch (error) {
            lib.setMessage("order-create-message", error.message || "商品加载失败。", "error");
        }
    }

    async function changeOrder(id, cancel) {
        if (cancel && !window.confirm("确认取消订单 #" + id + "？库存将自动恢复。")) return;
        const payload = new FormData();
        payload.append("id", id);
        if (!cancel) payload.append("orderStatus", "1");
        try {
            const result = await lib.requestJSON(cancel ? "/order/delete" : "/order/update", {method: "POST", body: payload});
            if (!result.success) throw new Error(result.message || "订单操作失败");
            lib.setMessage("order-list-message", cancel ? "订单已取消，库存已恢复。" : "订单已确认。", "success");
            loadOrders();
            if (cancel) loadProducts();
        } catch (error) {
            lib.setMessage("order-list-message", error.message || "订单操作失败。", "error");
        }
    }

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const userID = lib.tokenUserID();
        if (!userID) {
            lib.setMessage("order-create-message", "请先登录。", "error");
            return;
        }
        document.getElementById("order-user-id").value = userID;
        const submit = form.querySelector("[type='submit']");
        submit.disabled = true;
        try {
            const headers = {"Idempotency-Key": "web-" + Date.now() + "-" + Math.random().toString(36).slice(2, 10)};
            const result = await lib.requestJSON(form.action, {method: "POST", headers, body: new FormData(form)});
            if (!result.success) throw new Error(result.message || "订单创建失败");
            lib.setMessage("order-create-message", "待处理订单已创建。", "success");
            form.reset();
            loadOrders();
            loadProducts();
        } catch (error) {
            lib.setMessage("order-create-message", error.message || "订单创建失败。", "error");
        } finally {
            submit.disabled = false;
        }
    });

    filter.addEventListener("change", renderOrders);
    refresh.addEventListener("click", () => { loadOrders(); loadProducts(); });
    if (lib.getToken()) {
        loadOrders();
        loadProducts();
    }
});
