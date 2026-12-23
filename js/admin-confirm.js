(function () {
    "use strict";

    // The content security policy blocks inline handlers, so forms name their question in data-confirm.
    document.addEventListener("submit", function (event) {
        const question = event.target.getAttribute("data-confirm");
        if (question && !window.confirm(question)) {
            event.preventDefault();
        }
    });
})();
