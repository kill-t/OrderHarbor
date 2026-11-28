document.addEventListener("DOMContentLoaded", function () {
    const form = document.getElementById("product-update-form");
    if (!form) return;

    const lib = window.ProductLib;
    const createForm = document.getElementById("product-create-form");
    const editor = document.getElementById("product-editor");
    const title = document.getElementById("product-editor-title");
    const back = document.getElementById("close-product-edit");
    const search = document.getElementById("product-search");
    const stockFilter = document.getElementById("product-stock-filter");
    const cards = [...document.querySelectorAll("[data-product-id]")];
    const count = document.getElementById("product-count");
    const empty = document.getElementById("catalog-empty");

    function showEditor(product) {
        form.hidden = !product;
        createForm.hidden = !!product;
        back.hidden = !product;
        title.textContent = product ? "编辑商品 #" + product.id : "新增商品";
        if (product) {
            lib.setValue("product-id", product.id);
            lib.setValue("product-name", product.name);
            lib.setValue("product-num", product.num);
            lib.setValue("product-image", product.image);
            lib.setValue("product-url", product.url);
        }
        lib.setMessage("form-message", "");
        lib.setMessage("product-create-message", "");
        editor.scrollIntoView({block: "nearest"});
        (product ? form : createForm).elements.productName.focus({preventScroll: true});
    }

    function filterCatalog() {
        const query = search.value.trim().toLocaleLowerCase();
        const filter = stockFilter.value;
        let visible = 0;
        for (const card of cards) {
            const {productId, productName, productStock} = card.dataset;
            const stock = Number(productStock);
            const matchesQuery = !query || productName.toLocaleLowerCase().includes(query) ||
                ("#" + productId).includes(query);
            const matchesStock = filter === "all" ||
                (filter === "available" && stock > 0) ||
                (filter === "low" && stock > 0 && stock < 10) ||
                (filter === "empty" && stock === 0);
            card.hidden = !(matchesQuery && matchesStock);
            if (!card.hidden) visible++;
        }
        count.textContent = "显示 " + visible + " / " + cards.length + " 件商品";
        empty.hidden = visible > 0;
        empty.textContent = cards.length ? "没有符合条件的商品。" : "还没有商品。可用「新增商品」添加第一件商品。";
    }

    search.addEventListener("input", filterCatalog);
    stockFilter.addEventListener("change", filterCatalog);
    back.addEventListener("click", () => showEditor(null));
    document.getElementById("show-create-product").addEventListener("click", () => showEditor(null));
    document.querySelectorAll(".js-edit-product").forEach((button) => {
        button.addEventListener("click", () => showEditor(button.dataset));
    });
    document.querySelectorAll(".product-preview img").forEach((image) => {
        const hideBrokenImage = () => { image.hidden = true; };
        if (image.complete && !image.naturalWidth) hideBrokenImage();
        image.addEventListener("error", hideBrokenImage);
    });

    function bindSave(target, messageId, successMessage) {
        target.addEventListener("submit", async (event) => {
            event.preventDefault();
            const submit = target.querySelector("[type='submit']");
            submit.disabled = true;
            try {
                const result = await lib.requestJSON(target.action, {method: "POST", body: new FormData(target)});
                if (!result.success) throw new Error(result.message || "商品保存失败");
                lib.setMessage(messageId, successMessage, "success");
                window.setTimeout(() => window.location.reload(), 400);
            } catch (error) {
                lib.setMessage(messageId, error.message || "请求失败，请稍后重试。", "error");
                submit.disabled = false;
            }
        });
    }

    bindSave(form, "form-message", "商品已更新。");
    bindSave(createForm, "product-create-message", "商品已创建。");

    document.querySelectorAll(".js-delete-product").forEach((button) => {
        button.addEventListener("click", async () => {
            if (!window.confirm("确认删除商品「" + button.dataset.name + "」？")) return;
            const body = new FormData();
            body.append("id", button.dataset.id);
            button.disabled = true;
            try {
                const result = await lib.requestJSON("/product/delete", {method: "POST", body});
                if (!result.success) throw new Error(result.message || "商品删除失败");
                window.location.reload();
            } catch (error) {
                lib.setMessage("catalog-message", error.message || "请求失败，请稍后重试。", "error");
                button.disabled = false;
            }
        });
    });
});
