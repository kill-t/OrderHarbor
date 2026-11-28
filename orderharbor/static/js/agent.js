document.addEventListener("DOMContentLoaded", function () {
    const form = document.getElementById("agent-form");
    if (!form) return;

    const lib = window.ProductLib;
    const input = document.getElementById("agent-input");
    const messages = document.getElementById("agent-messages");
    const traces = document.getElementById("agent-traces");
    const mode = document.getElementById("agent-mode");
    const reset = document.getElementById("agent-reset");
    const controls = [reset, document.getElementById("agent-send"), ...document.querySelectorAll("[data-prompt]")];
    let busy = false;
    let conversationID = "";
    let confirmationBox = null;

    function setBusy(value) {
        busy = value;
        for (const control of controls) control.disabled = value;
        if (confirmationBox) confirmationBox.querySelector("button").disabled = value;
    }

    function addMessage(role, text) {
        const item = document.createElement("article");
        item.className = "chat-message " + role;
        const label = document.createElement("span");
        label.className = "chat-role";
        label.textContent = role === "user" ? "你" : "订单客服";
        const content = document.createElement("p");
        content.textContent = text;
        item.append(label, content);
        messages.appendChild(item);
        messages.scrollTop = messages.scrollHeight;
        return item;
    }

    function showTraces(items = [], usage = {}) {
        const duration = items.reduce((total, item) => total + (item.durationMs || 0), 0);
        document.getElementById("agent-tool-count").textContent = String(items.length);
        document.getElementById("agent-tool-duration").textContent = duration + " ms";
        document.getElementById("agent-token-count").textContent = String(usage.totalTokens || 0);
        traces.replaceChildren();
        if (!items.length) {
            const empty = document.createElement("p");
            empty.className = "trace-empty";
            empty.textContent = "本轮没有工具调用。";
            traces.appendChild(empty);
            return;
        }
        for (const trace of items) {
            const item = document.createElement("details");
            item.className = "trace-item" + (trace.success ? "" : " is-failed");
            const head = document.createElement("summary");
            head.className = "trace-head";
            const name = document.createElement("strong");
            name.textContent = trace.name;
            const durationLabel = document.createElement("span");
            durationLabel.textContent = trace.durationMs + " ms";
            head.append(name, durationLabel);
            const body = document.createElement("pre");
            body.textContent = JSON.stringify({arguments: trace.arguments, result: trace.result}, null, 2);
            item.append(head, body);
            traces.appendChild(item);
        }
    }

    async function refreshMetrics() {
        if (!lib.getToken()) return;
        try {
            const result = await lib.requestJSON("/agent/metrics");
            if (!result.success || !result.data) return;
            const data = result.data;
            const total = Number(data.requests || 0);
            const successful = Number(data.successfulRequests || 0);
            document.getElementById("agent-success-rate").textContent = total ? Math.round(successful * 1000 / total) / 10 + "%" : "0%";
            document.getElementById("agent-tool-failures").textContent = String(data.toolFailures || 0);
            document.getElementById("agent-total-tokens").textContent = String(data.totalTokens || 0);
            document.getElementById("agent-average-latency").textContent = Math.round(Number(data.averageLatencyMs || 0)) + " ms";
            document.getElementById("agent-confirmations").textContent = String(data.confirmations || 0);
        } catch (_) {
            // A temporary metrics failure does not interrupt the conversation.
        }
    }

    function clearConfirmation() {
        if (confirmationBox) confirmationBox.remove();
        confirmationBox = null;
    }

    function addConfirmation(confirmation) {
        clearConfirmation();
        const box = document.createElement("div");
        box.className = "confirmation-bar";
        const label = document.createElement("span");
        label.textContent = "确认取消订单 " + confirmation.orderId + "？";
        const button = document.createElement("button");
        button.className = "danger-confirm-btn";
        button.type = "button";
        button.textContent = "确认取消";
        button.addEventListener("click", async () => {
            if (busy) return;
            setBusy(true);
            try {
                const result = await lib.requestJSON("/agent/confirm", {
                    method: "POST",
                    headers: {"Content-Type": "application/json"},
                    body: JSON.stringify({conversationId: conversationID, token: confirmation.token})
                });
                if (!result.success) throw new Error(result.message || "操作失败");
                clearConfirmation();
                addMessage("assistant", result.data.message);
                showTraces(result.data.toolCalls, result.data.usage);
                refreshMetrics();
            } catch (error) {
                label.textContent = error.message || "确认失败。";
            } finally {
                setBusy(false);
            }
        });
        box.append(label, button);
        confirmationBox = box;
        messages.appendChild(box);
        messages.scrollTop = messages.scrollHeight;
    }

    async function sendMessage(text) {
        if (busy) return;
        if (!lib.getToken()) {
            addMessage("assistant", "请先登录，再使用智能客服。");
            return;
        }
        setBusy(true);
        addMessage("user", text);
        const loading = addMessage("assistant", "正在处理…");
        try {
            const result = await lib.requestJSON("/agent/chat", {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({conversationId: conversationID, message: text})
            });
            if (!result.success) throw new Error(result.message || "客服请求失败");
            loading.remove();
            if (result.data.conversationId !== conversationID ||
                result.data.toolCalls.some((item) => item.name === "cancel_my_pending_order")) {
                clearConfirmation();
            }
            conversationID = result.data.conversationId;
            addMessage("assistant", result.data.message);
            showTraces(result.data.toolCalls, result.data.usage);
            if (result.data.confirmation) addConfirmation(result.data.confirmation);
            refreshMetrics();
        } catch (error) {
            loading.remove();
            addMessage("assistant", error.message || "请求失败，请稍后重试。");
        } finally {
            setBusy(false);
        }
    }

    form.addEventListener("submit", (event) => {
        event.preventDefault();
        const text = input.value.trim();
        if (!text || busy) return;
        if (lib.getToken()) input.value = "";
        sendMessage(text);
    });

    document.querySelectorAll("[data-prompt]").forEach((button) => {
        button.addEventListener("click", () => sendMessage(button.dataset.prompt));
    });

    reset.addEventListener("click", () => {
        const oldID = conversationID;
        conversationID = "";
        clearConfirmation();
        messages.replaceChildren();
        addMessage("assistant", "新会话已开始。你想查订单、库存还是配送规则？");
        showTraces();
        input.value = "";
        if (oldID) {
            lib.requestJSON("/agent/reset", {
                method: "POST", headers: {"Content-Type": "application/json"},
                body: JSON.stringify({conversationId: oldID})
            }).catch(() => {});
        }
    });

    function updateMode(text, ready) {
        mode.textContent = text;
        mode.classList.toggle("is-ready", ready);
        mode.classList.toggle("is-offline", !ready);
    }

    if (!lib.getToken()) {
        updateMode("需要登录", false);
        return;
    }
    lib.requestJSON("/agent/status").then((result) => {
        if (!result.success) {
            updateMode(result.httpStatus === 401 ? "需要登录" : "状态不可用", false);
            return;
        }
        const provider = {grok: "Grok", deepseek: "DeepSeek"}[result.data.provider] || result.data.provider;
        updateMode(result.data.mode === "live" ? provider + " 在线" : "本地演示", true);
        document.getElementById("agent-model").textContent = result.data.model;
    }).catch(() => updateMode("状态不可用", false));
    refreshMetrics();
});
