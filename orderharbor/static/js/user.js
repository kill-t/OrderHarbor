document.addEventListener("DOMContentLoaded", function () {
    const lib = window.ProductLib;
    const loginForm = document.getElementById("user-login-form");
    const createForm = document.getElementById("user-create-form");
    const profileForm = document.getElementById("user-profile-form");
    if (!lib || !loginForm) return;

    const tabs = [...document.querySelectorAll("[data-account-tab]")];
    const panels = [...document.querySelectorAll("[data-account-panel]")];
    const profileTab = tabs.find((tab) => tab.dataset.accountTab === "profile");

    function showTab(name) {
        if (name === "profile" && !lib.getToken()) name = "login";
        for (const tab of tabs) {
            tab.setAttribute("aria-pressed", String(tab.dataset.accountTab === name));
        }
        for (const panel of panels) {
            panel.hidden = panel.dataset.accountPanel !== name;
        }
    }

    async function loadProfile() {
        const id = lib.tokenUserID();
        if (!id) return;
        try {
            const result = await lib.requestJSON("/user/" + id);
            if (!result.success || !result.data) throw new Error(result.message || "资料加载失败。");
            lib.setValue("profile-id", result.data.id);
            lib.setValue("profile-nick-name", result.data.nickName);
            lib.setValue("profile-user-name", result.data.userName);
            document.getElementById("session-message").textContent = "当前账户：" + result.data.userName;
        } catch (error) {
            lib.setMessage("user-profile-message", error.message, "error");
            if (!lib.getToken()) {
                profileTab.hidden = true;
                showTab("login");
                lib.setMessage("user-login-message", "请重新登录。", "error");
            }
        }
    }

    function bindAccountForm(form, messageId, afterSuccess) {
        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            const submit = form.querySelector("[type='submit']");
            submit.disabled = true;
            lib.setMessage(messageId, "");
            try {
                const result = await lib.requestJSON(form.action, {method: "POST", body: new FormData(form)});
                if (!result.success) throw new Error(result.message || "请求失败，请稍后重试。");
                afterSuccess(result);
            } catch (error) {
                lib.setMessage(messageId, error.message || "请求失败，请稍后重试。", "error");
            } finally {
                submit.disabled = false;
            }
        });
    }

    bindAccountForm(loginForm, "user-login-message", (result) => {
        lib.setToken(result.data.token);
        loginForm.elements.password.value = "";
        profileTab.hidden = false;
        showTab("profile");
        loadProfile();
    });

    bindAccountForm(createForm, "user-create-message", (result) => {
        createForm.reset();
        loginForm.elements.userName.value = result.data.userName;
        lib.setMessage("user-create-message", "账户已创建，可切换到登录。", "success");
    });

    bindAccountForm(profileForm, "user-profile-message", () => {
        profileForm.elements.password.value = "";
        lib.setMessage("user-profile-message", "资料已保存。", "success");
        loadProfile();
    });

    for (const tab of tabs) {
        tab.addEventListener("click", () => showTab(tab.dataset.accountTab));
    }
    if (lib.getToken()) {
        profileTab.hidden = false;
        showTab("profile");
        loadProfile();
    }
});
