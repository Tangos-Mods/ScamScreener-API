(function () {
    "use strict";

    // Reused because creating a collator is what makes localeCompare() slow for thousands of items.
    const collator = new Intl.Collator(undefined, { sensitivity: "base" });
    const groupedFormatter = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });
    const dayTimeFormatter = new Intl.DateTimeFormat("en-GB", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" });

    // Numbers and words

    function roundTo(value, digits) {
        const factor = 10 ** digits;
        // Adding 0 turns "-0" into "0".
        return Math.round(value * factor) / factor + 0;
    }

    function formatCompactNumber(value) {
        if (typeof value !== "number" || !Number.isFinite(value)) {
            return "-";
        }
        if (roundTo(value, 2) < 0) {
            return `-${formatCompactNumber(-value)}`;
        }
        // Rounded before the unit is chosen, so 999,950 becomes "1M" and not "1000k".
        const plain = roundTo(value, value < 10 ? 2 : value < 100 ? 1 : 0);
        if (plain < 10000) {
            return groupedFormatter.format(plain);
        }
        const thousands = roundTo(value / 1e3, 1);
        if (thousands < 1000) {
            return `${thousands}k`;
        }
        const millions = roundTo(value / 1e6, 2);
        return millions < 1000 ? `${millions}M` : `${groupedFormatter.format(value / 1e9)}B`;
    }

    function formatPercent(value) {
        return typeof value === "number" ? `${formatCompactNumber(roundTo(value, 1))}%` : "no";
    }

    function formatUpdated(timestamp) {
        return timestamp ? `Updated ${dayTimeFormatter.format(timestamp)} UTC` : "";
    }

    // Percent below the 7-day average, negative for a price above it.
    function dealOf(price, average) {
        if (!average) {
            return null;
        }
        // Averages arrive rounded to whole coins, so half a coin of difference says nothing.
        return Math.abs(price - average) <= 0.5 ? 0 : (1 - price / average) * 100;
    }

    function describeDeal(deal) {
        if (deal === null) {
            return { text: "No average yet", tone: "unknown", width: 0 };
        }
        const percent = Math.round(Math.abs(deal));
        if (percent === 0) {
            return { text: "same as usual", tone: "same", width: 0 };
        }
        const width = Math.min(percent, 20) * 5;
        return deal > 0
            ? { text: `${Math.min(percent, 99)}% below`, tone: "below", width }
            : { text: `${percent > 999 ? "999%+" : `${percent}%`} above`, tone: "above", width };
    }

    // The list

    function buildItems(products) {
        const nameCounts = new Map();
        for (const { item_name: name } of Object.values(products)) {
            nameCounts.set(name, (nameCounts.get(name) || 0) + 1);
        }
        return Object.entries(products).map(([key, entry]) => {
            const title = entry.item_name || key;
            const hasBothSides = entry.buy && entry.sell;
            return {
                ...entry,
                key,
                title,
                // The Bazaar answers 0 for a side without orders, that is no price.
                buy: entry.buy || null,
                sell: entry.sell || null,
                spread: hasBothSides ? entry.spread : null,
                spreadPercentage: hasBothSides ? entry.spreadPercentage : null,
                // An average below half a coin arrives as 0, that is nothing to compare with.
                avg7d: entry.avg7d || null,
                avg30d: entry.avg30d || null,
                deal: dealOf(entry.price, entry.avg7d),
                isNameShared: nameCounts.get(entry.item_name) > 1,
                searchText: `${title}\n${key}`.toLowerCase(),
            };
        });
    }

    function findItems(items, query) {
        const words = query.trim().toLowerCase().replace(/’/g, "'").split(/\s+/);
        return items.filter((item) => words.every((word) => item.searchText.includes(word)));
    }

    function compareItems(left, right, field, direction) {
        const sign = direction === "asc" ? 1 : -1;
        let order;
        if (field === "title") {
            order = collator.compare(left.title, right.title) * sign;
        } else {
            const isLeftMissing = typeof left[field] !== "number";
            const isRightMissing = typeof right[field] !== "number";
            // Items without a value stay at the end, whatever the direction.
            order = isLeftMissing || isRightMissing ? isLeftMissing - isRightMissing : (left[field] - right[field]) * sign;
        }
        return order || collator.compare(left.title, right.title) || collator.compare(left.key, right.key);
    }

    function sortItems(items, field, direction) {
        return items.sort((left, right) => compareItems(left, right, field, direction));
    }

    function lowestBinTexts(item) {
        const deal = describeDeal(item.deal);
        const avg7d = formatCompactNumber(item.avg7d);
        const avg30d = formatCompactNumber(item.avg30d);
        return {
            title: item.title,
            key: item.key,
            price: formatCompactNumber(item.price),
            stack: item.count > 1 ? `each, ${item.count} for\u00a0${formatCompactNumber(item.price * item.count)}` : "",
            deal: deal.text,
            avg7d,
            avg30d,
            // Phones have no room for column heads, so these say what they are.
            shortDeal: deal.width > 0 ? `${deal.text} 7d` : deal.text,
            averages: item.avg7d || item.avg30d ? `7d\u00a0${avg7d}, 30d\u00a0${avg30d}` : "",
        };
    }

    function bazaarTexts(item) {
        return {
            title: item.title,
            key: item.key,
            buy: formatCompactNumber(item.buy),
            sell: formatCompactNumber(item.sell),
            spread: formatCompactNumber(item.spread),
            spreadPercentage: formatPercent(item.spreadPercentage),
            buyVolume: formatCompactNumber(item.buyVolume),
            sellVolume: formatCompactNumber(item.sellVolume),
        };
    }

    if (typeof module === "object") {
        // For the tests, everything below needs the page.
        module.exports = {
            formatCompactNumber, formatUpdated, describeDeal, buildItems, findItems, sortItems, lowestBinTexts, bazaarTexts,
        };
        return;
    }

    const root = document.getElementById("marketguard-app");
    const isBazaar = root.dataset.view === "bazaar";
    const refreshIntervalMs = Number(root.dataset.refreshIntervalMs);
    const grid = document.getElementById("market-grid");
    const table = grid.closest("table");
    const rowTemplate = document.getElementById("market-row");
    const sentinel = document.getElementById("market-sentinel");
    const moreButton = document.getElementById("market-more-button");
    const moreNote = document.getElementById("market-more-note");
    const alertSlot = document.getElementById("market-alert-slot");
    const emptyState = document.getElementById("market-empty-state");
    const emptyMessage = document.getElementById("market-empty-message");
    const emptyButton = document.getElementById("market-empty-button");
    const refreshButton = document.getElementById("market-refresh-button");
    const refreshCountdown = document.getElementById("market-refresh-countdown");
    const lastUpdated = document.getElementById("market-last-updated");
    const productCount = document.getElementById("market-product-count");
    const dataState = document.getElementById("market-data-state");
    const searchInput = document.getElementById("market-search-input");
    const sortField = document.getElementById("market-sort-field");

    const requestTimeoutMs = 30000;
    const oldDataMs = 15 * 60 * 1000;
    const typingDelayMs = 200;
    const batchSize = 50;
    const fillStepMs = 40;
    const placeholderRows = 12;
    // After that many batches the button has to be pressed, or nobody would ever reach the footer.
    const automaticBatches = 4;
    const nameBatchSize = 24;
    const nameRetryDelayMs = 30000;
    const loadingName = "Loading name";
    const states = {
        loading: ["blue", "clock", "Loading"],
        refreshing: ["blue", "again", "Refreshing"],
        live: ["green", "", "Live"],
        stale: ["gold", "clock", "Stale data"],
        error: ["red", "warn", "Not available"],
    };

    let allItems = [];
    let items = [];
    let rowLimit = batchSize;
    let batchesLeft = automaticBatches;
    let failure = "";
    let isLoading = false;
    let nextRefreshAt = Date.now() + refreshIntervalMs;
    let typingTimer = 0;
    const rows = [];
    const resolvedPlayerNames = new Map();
    const unresolvedPlayerNames = new Set();
    const pendingPlayerNames = new Set();
    const playerNameRetryAt = new Map();

    // Rows are filled again instead of being built anew, that keeps thousands of them quick.

    function setText(element, text) {
        if (element.textContent !== text) {
            element.textContent = text;
        }
    }

    function addRow() {
        const element = document.importNode(rowTemplate.content, true).firstElementChild;
        const row = {
            element,
            cells: element.querySelectorAll("[data-cell]"),
            deals: element.querySelectorAll(".deal"),
            track: element.querySelector(".balance-track > svg"),
            bar: element.querySelector(".balance-track > svg > rect"),
            tone: "unknown",
        };
        rows.push(row);
        grid.append(element);
        return row;
    }

    function fillRow(row, item) {
        const texts = isBazaar ? bazaarTexts(item) : { ...lowestBinTexts(item), seller: sellerText(item.auctioneerUuid) };
        for (const cell of row.cells) {
            const text = texts[cell.dataset.cell];
            if (cell.textContent !== text) {
                cell.textContent = text;
                cell.classList.toggle("ghost", text === loadingName);
                if (cell.dataset.cell === "key") {
                    breakAfterSeparators(cell);
                }
            }
        }
        row.item = item;
        row.element.classList.toggle("needs-id", item.isNameShared);
        if (!isBazaar) {
            drawDeal(row, describeDeal(item.deal));
        }
    }

    // Lets a long id go on in the next line after "_", ";" and "+" instead of in the middle of a word.
    function breakAfterSeparators(cell) {
        const parts = cell.textContent.replace(/[_;+]+/g, "$&\n").split("\n");
        cell.replaceChildren(...parts.flatMap((part) => [part, document.createElement("wbr")]));
    }

    function drawDeal(row, { tone, width }) {
        for (const deal of row.deals) {
            deal.classList.replace(`is-${row.tone}`, `is-${tone}`);
        }
        row.tone = tone;
        // Grows from the middle. The end behind the middle is cut off, so only the outer one is round.
        row.track.setAttribute("x", tone === "above" ? "50%" : "0");
        row.bar.setAttribute("x", tone === "above" ? "-20%" : `${100 - width}%`);
        row.bar.setAttribute("width", `${width + 20}%`);
    }

    function applyFiltersAndSort() {
        const [field, direction] = sortField.value.split(":");
        items = sortItems(findItems(allItems, searchInput.value), field, direction);
        for (const button of document.querySelectorAll("[data-sort]")) {
            const head = button.closest("th");
            if (button.dataset.sort === field) {
                head.setAttribute("aria-sort", direction === "asc" ? "ascending" : "descending");
            } else {
                head.removeAttribute("aria-sort");
            }
        }
    }

    function render() {
        const query = searchInput.value.trim();
        const hasItems = allItems.length > 0;
        const total = `${groupedFormatter.format(allItems.length)} ${allItems.length === 1 ? "item" : "items"}`;

        alertSlot.hidden = !failure || !hasItems;
        table.hidden = items.length === 0;
        emptyState.hidden = items.length > 0;
        if (hasItems) {
            setText(alertSlot.lastElementChild, `${failure} You still see the last prices. The page tries again by itself.`);
            setText(productCount, query ? `${groupedFormatter.format(items.length)} of ${total}` : total);
            setText(emptyMessage, `Nothing found for “${query}”. Try a shorter name.`);
            setText(emptyButton, "Clear search");
        } else {
            setText(productCount, failure ? "" : total);
            setText(emptyMessage, failure ? `${failure} The page tries again by itself.` : "There are no prices right now.");
            setText(emptyButton, "Try again");
        }
        table.setAttribute("aria-busy", "false");
        for (const row of rows.splice(Math.min(rowLimit, items.length))) {
            row.element.remove();
        }
        void fillRows(0);
    }

    // Pauses between batches when it takes long, so typing and scrolling stay smooth while thousands of rows change.
    async function fillRows(first) {
        const current = items;
        const end = Math.min(rowLimit, current.length);
        sentinel.hidden = end === current.length;
        moreNote.hidden = sentinel.hidden || !observer || batchesLeft === 0;
        let pauseAt = performance.now() + fillStepMs;
        for (let index = first; index < end; index += 1) {
            if (index % batchSize === 0 && performance.now() > pauseAt) {
                await new Promise((resolve) => window.setTimeout(resolve));
                if (items !== current) {
                    return;
                }
                pauseAt = performance.now() + fillStepMs;
            }
            fillRow(rows[index] || addRow(), current[index]);
        }
        if (observer) {
            // The observer only reports changes. In a high window the sentinel can stay within
            // its margin after a batch; observing it anew makes the next batch load as well.
            observer.unobserve(sentinel);
            observer.observe(sentinel);
        }
        if (!isBazaar) {
            void resolveVisiblePlayerNames();
        }
    }

    function startOver() {
        rowLimit = batchSize;
        batchesLeft = automaticBatches;
        productCount.setAttribute("aria-live", "polite");
        applyFiltersAndSort();
        if (allItems.length > 0) {
            render();
        }
    }

    function showMore() {
        rowLimit += batchSize;
        void fillRows(rows.length);
    }

    // Names of the sellers

    function sellerText(uuid) {
        if (unresolvedPlayerNames.has(uuid) || playerNameRetryAt.has(uuid)) {
            return resolvedPlayerNames.get(uuid) || `${uuid.slice(0, 8)}…`;
        }
        return resolvedPlayerNames.get(uuid) || loadingName;
    }

    async function resolveVisiblePlayerNames() {
        const now = Date.now();
        const uuids = [];
        for (const { item } of rows) {
            const uuid = item.auctioneerUuid;
            if (
                resolvedPlayerNames.has(uuid)
                || unresolvedPlayerNames.has(uuid)
                || pendingPlayerNames.has(uuid)
                || (playerNameRetryAt.get(uuid) || 0) > now
            ) {
                continue;
            }
            pendingPlayerNames.add(uuid);
            uuids.push(uuid);
            if (uuids.length >= nameBatchSize) {
                break;
            }
        }
        if (uuids.length === 0) {
            return;
        }

        let answered = false;
        let retryDelayMs = nameRetryDelayMs;
        try {
            const response = await fetch(`${root.dataset.basePath}/api/player-names`, {
                method: "POST",
                headers: {
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                cache: "no-store",
                signal: AbortSignal.timeout?.(requestTimeoutMs),
                body: JSON.stringify({ uuids }),
            });
            if (response.ok) {
                rememberPlayerNames(uuids, await response.json());
                answered = true;
            } else {
                retryDelayMs = Math.max(retryDelayMs, retryAfterMs(response));
            }
        } catch (_error) {
            // The short id stays in place if the name lookup is unavailable.
        }
        for (const uuid of uuids) {
            pendingPlayerNames.delete(uuid);
            if (!resolvedPlayerNames.has(uuid) && !unresolvedPlayerNames.has(uuid)) {
                playerNameRetryAt.set(uuid, Date.now() + retryDelayMs);
            }
        }
        for (const row of rows) {
            if (uuids.includes(row.item.auctioneerUuid)) {
                fillRow(row, row.item);
            }
        }
        if (answered && uuids.length === nameBatchSize) {
            // A full batch means that more visible rows may still wait for their name.
            void resolveVisiblePlayerNames();
        }
    }

    function rememberPlayerNames(uuids, payload) {
        for (const [uuid, name] of Object.entries(payload.playerNames)) {
            resolvedPlayerNames.set(uuid, name);
        }
        // Players whose lookup failed for now are asked for again later, those without a profile are not.
        const temporarilyUnavailable = new Set(payload.unavailable);
        for (const uuid of uuids) {
            if (!resolvedPlayerNames.has(uuid) && !temporarilyUnavailable.has(uuid)) {
                unresolvedPlayerNames.add(uuid);
            }
        }
    }

    // Loading and refreshing

    function retryAfterMs(response) {
        return (Number(response.headers.get("retry-after")) || 0) * 1000;
    }

    async function fetchMarketData() {
        const response = await fetch(root.dataset.apiUrl, {
            headers: {
                Accept: "application/json",
            },
            cache: "no-store",
            // Without a limit, one request that never gets an answer blocks all later refreshes.
            // Browsers from before 2022 have none.
            signal: AbortSignal.timeout?.(requestTimeoutMs),
        });
        if (response.ok) {
            const data = await response.json();
            // Hypixel can repeat old prices. Both times are from servers, the clock of the visitor may be wrong.
            const isOld = Date.parse(response.headers.get("date")) - data.lastUpdated > oldDataMs;
            return { ...data, isStale: isOld || response.headers.get("x-data-stale") === "true" };
        }

        const error = new Error(`Status ${response.status}`);
        error.waitMs = retryAfterMs(response);
        if (response.status === 429) {
            error.userMessage = "Too many requests right now.";
        } else {
            const { detail } = await response.json().catch(() => ({}));
            error.userMessage = typeof detail === "string" ? detail : "";
        }
        throw error;
    }

    function showState(name) {
        const [tone, icon, text] = states[name];
        dataState.className = `chip chip-${tone}`;
        dataState.querySelector(".dot").hidden = Boolean(icon);
        dataState.querySelector(".icon").toggleAttribute("hidden", !icon);
        if (icon) {
            dataState.querySelector("use").setAttribute("href", `#i-${icon}`);
        }
        dataState.lastElementChild.textContent = text;
    }

    function showCountdown(hasNewTime) {
        const seconds = Math.max(0, Math.ceil((nextRefreshAt - Date.now()) / 1000));
        refreshCountdown.textContent = `${seconds}s`;
        // Screen readers read the name of the focused button again whenever it changes.
        if (hasNewTime || document.activeElement !== refreshButton) {
            refreshButton.setAttribute("aria-label", `Refresh now, next update in ${seconds} ${seconds === 1 ? "second" : "seconds"}`);
        }
    }

    async function refresh() {
        if (isLoading) {
            return;
        }
        isLoading = true;
        refreshButton.setAttribute("aria-busy", "true");
        showState(allItems.length > 0 ? "refreshing" : "loading");
        // Screen readers say how many items a search found, but not every change of the total.
        productCount.setAttribute("aria-live", allItems.length > 0 ? "off" : "polite");
        let waitMs = refreshIntervalMs;
        try {
            const data = await fetchMarketData();
            allItems = buildItems(data.products);
            failure = "";
            lastUpdated.textContent = formatUpdated(data.lastUpdated);
            showState(data.isStale ? "stale" : "live");
        } catch (error) {
            // Only errors created above carry a text for visitors; the browser's own ones are technical.
            failure = error.userMessage || "The price service could not be reached.";
            waitMs = error.waitMs || refreshIntervalMs;
            showState(allItems.length > 0 ? "stale" : "error");
        }
        isLoading = false;
        refreshButton.setAttribute("aria-busy", "false");
        nextRefreshAt = Date.now() + waitMs;
        showCountdown(true);
        applyFiltersAndSort();
        render();
    }

    function tick() {
        showCountdown(false);
        // A hidden tab waits: half a megabyte a minute for data that nobody looks at.
        if (!document.hidden && Date.now() >= nextRefreshAt) {
            void refresh();
        }
    }

    const observer = "IntersectionObserver" in window && new IntersectionObserver(
        (entries) => {
            if (entries.some((entry) => entry.isIntersecting) && batchesLeft > 0) {
                batchesLeft -= 1;
                showMore();
            }
        },
        { rootMargin: "640px 0px" }
    );

    refreshButton.addEventListener("click", refresh);
    moreButton.addEventListener("click", function () {
        batchesLeft = automaticBatches;
        const firstNew = rows.length;
        showMore();
        if (sentinel.hidden) {
            // The button is gone, so the keyboard goes on from the first new item.
            const head = rows[firstNew].element.firstElementChild;
            head.tabIndex = -1;
            head.focus({ preventScroll: true });
        }
    });
    emptyButton.addEventListener("click", async function () {
        if (allItems.length > 0) {
            searchInput.value = "";
            searchInput.focus();
            startOver();
            return;
        }
        await refresh();
        if (emptyState.hidden) {
            // The button is gone, so the keyboard goes on from the other one that does the same.
            refreshButton.focus();
        }
    });
    searchInput.addEventListener("input", function () {
        window.clearTimeout(typingTimer);
        typingTimer = window.setTimeout(startOver, typingDelayMs);
    });
    sortField.addEventListener("change", startOver);
    for (const button of document.querySelectorAll("[data-sort]")) {
        button.addEventListener("click", function () {
            const [field, direction] = sortField.value.split(":");
            const firstDirection = button.dataset.sort === "title" ? "asc" : "desc";
            const otherDirection = direction === "asc" ? "desc" : "asc";
            sortField.value = `${button.dataset.sort}:${button.dataset.sort === field ? otherDirection : firstDirection}`;
            startOver();
        });
    }

    applyFiltersAndSort();
    for (let index = 0; index < placeholderRows; index += 1) {
        addRow();
    }
    showCountdown(true);
    void refresh();
    window.setInterval(tick, 1000);
    document.addEventListener("visibilitychange", tick);
}());
