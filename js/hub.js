(function () {
    "use strict";

    const sizeLabel = function (bytes) {
        if (bytes < 1024 * 1024) {
            return Math.max(1, Math.round(bytes / 1024)) + " KB";
        }
        return (bytes / 1024 / 1024).toFixed(1).replace(".0", "") + " MB";
    };

    // Menu on small screens
    const side = document.querySelector(".side");
    const menuButton = document.querySelector(".side-toggle");
    if (menuButton) {
        menuButton.addEventListener("click", function () {
            const open = side.classList.toggle("is-open");
            menuButton.setAttribute("aria-expanded", String(open));
            menuButton.querySelector("use").setAttribute("href", open ? "#i-cross" : "#i-menu");
            menuButton.querySelector("span").textContent = open ? "Close" : "Menu";
        });
    }

    document.addEventListener("click", function (event) {
        const close = event.target.closest("[data-close-notice]");
        if (close) {
            close.closest(".notice").remove();
            const heading = document.querySelector("h1");
            heading.tabIndex = -1;
            heading.focus({ preventScroll: true });
        }
    });

    // The question before something gets deleted
    const closeQuestion = function (question) {
        question.open = false;
        question.querySelector("summary").focus();
    };
    document.querySelectorAll(".ask").forEach(function (question) {
        const keep = question.querySelector("[data-keep]");
        const field = question.querySelector("input:not([type=hidden]), select");
        keep.addEventListener("click", function () {
            closeQuestion(question);
        });
        question.addEventListener("toggle", function () {
            if (question.open) {
                (field || keep).focus();
            }
        });
    });
    document.addEventListener("keydown", function (event) {
        const question = event.target.closest(".ask[open]") || document.querySelector(".ask[open]");
        if (event.key === "Escape" && question) {
            closeQuestion(question);
        }
    });

    // Sort list on small screens, its options hold addresses
    const sortSelect = document.querySelector("select[data-go]");
    if (sortSelect) {
        sortSelect.addEventListener("change", function () {
            window.location.assign(sortSelect.value);
        });
    }

    // Upload box
    const box = document.querySelector("form.drop");
    if (!box) {
        return;
    }
    const input = box.querySelector("input[type=file]");
    const title = box.querySelector(".drop-text strong");
    const text = box.querySelector(".drop-text span");
    const icon = box.querySelector(".tile use");
    const start = { state: box.dataset.state, title: title.textContent, text: text.textContent, icon: icon.getAttribute("href") };
    const maxBytes = Number(box.dataset.maxBytes);

    const show = function (state, newTitle, newText, newIcon) {
        box.dataset.state = state;
        title.textContent = newTitle;
        text.textContent = newText;
        icon.setAttribute("href", newIcon);
    };
    const reset = function () {
        input.value = "";
        show(start.state, start.title, start.text, start.icon);
    };
    const pick = function () {
        const file = input.files[0];
        if (!file) {
            reset();
        } else if (file.size > maxBytes) {
            input.value = "";
            show("error", "This file is too big", "It has " + sizeLabel(file.size) + ", the limit is " + sizeLabel(maxBytes) + ". Nothing was uploaded.", "#i-warn");
        } else {
            show("ready", file.name, sizeLabel(file.size) + ", ready to upload", "#i-doc");
            box.querySelector(".drop-send").focus();
        }
    };

    input.addEventListener("change", pick);
    box.querySelector(".drop-reset").addEventListener("click", function () {
        window.stop();
        reset();
        input.focus();
    });
    box.addEventListener("submit", function () {
        show("sending", "Uploading and checking your cases", "This can take a moment.", "#i-up");
    });
    // A page restored by the back button must not hang in the sending state
    window.addEventListener("pageshow", function (event) {
        if (event.persisted) {
            reset();
        }
    });

    ["dragenter", "dragover"].forEach(function (name) {
        box.addEventListener(name, function (event) {
            event.preventDefault();
            box.classList.add("is-over");
        });
    });
    ["dragleave", "drop"].forEach(function (name) {
        box.addEventListener(name, function (event) {
            event.preventDefault();
            box.classList.remove("is-over");
        });
    });
    box.addEventListener("drop", function (event) {
        if (box.dataset.state === "sending" || !event.dataTransfer.files.length) {
            return;
        }
        if (event.dataTransfer.files.length > 1) {
            input.value = "";
            show("error", "One file at a time", "Nothing was uploaded. Drop a single file here.", "#i-warn");
            return;
        }
        input.files = event.dataTransfer.files;
        pick();
    });
})();
