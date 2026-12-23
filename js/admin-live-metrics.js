(function () {
    const root = document.getElementById("live-api-metrics");
    if (!root) {
        return;
    }

    const streamUrl = root.dataset.streamUrl || "";
    const initialSnapshotRaw = root.dataset.initialSnapshot || "{}";
    const endpointRows = document.getElementById("live-endpoint-rows");
    const endpointRow = document.getElementById("live-endpoint-row");
    const noTraffic = document.getElementById("live-endpoint-empty");
    const connectionState = document.getElementById("live-state");
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const animationHandles = new WeakMap();
    const rowCache = new Map();
    const fields = {
        totalToday: field("live-total-today"),
        total10s: field("live-total-10s"),
        total60s: field("live-total-60s"),
        totalAllTime: field("live-total-all-time"),
        publicToday: field("live-public-today"),
        public10s: field("live-public-10s"),
        publicRps: field("live-public-rps"),
        public60s: field("live-public-60s"),
        publicTotal: field("live-public-total"),
        clientToday: field("live-client-today"),
        client10s: field("live-client-10s"),
        clientRps: field("live-client-rps"),
        client60s: field("live-client-60s"),
        clientTotal: field("live-client-total"),
        internalToday: field("live-internal-today"),
        internal10s: field("live-internal-10s"),
        internalRps: field("live-internal-rps"),
        internal60s: field("live-internal-60s"),
        internalTotal: field("live-internal-total"),
        playersCacheHitRate: field("players-cache-hit-rate"),
        playersAverageResponseMs: field("players-average-response-ms"),
        playersActiveUpstreamLoads: field("players-active-upstream-loads"),
        playersCoalescedWaiters: field("players-coalesced-waiters"),
        playersUpstreamFailures: field("players-upstream-failures"),
    };

    // Rows on phones repeat some numbers in a small second line, those copies name the id they follow
    function field(id) {
        return document.querySelectorAll(`#${id}, [data-copy="${id}"]`);
    }

    function groupThousands(value) {
        return String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    }

    function formatInteger(value) {
        const numeric = Number(value);
        if (!Number.isFinite(numeric)) {
            return "0";
        }
        return groupThousands(String(Math.round(numeric)));
    }

    function formatRate(value) {
        const numeric = Number(value);
        return Number.isFinite(numeric) ? numeric.toFixed(2) : "0.00";
    }

    function clearAnimationHandle(element) {
        const handle = animationHandles.get(element);
        if (handle) {
            if (Array.isArray(handle.frames)) {
                handle.frames.forEach(function (frameHandle) {
                    window.cancelAnimationFrame(frameHandle);
                });
            }
            if (handle.timeout) {
                window.clearTimeout(handle.timeout);
            }
            animationHandles.delete(element);
        }
    }

    function isDigitCharacter(value) {
        return value >= "0" && value <= "9";
    }

    function buildDigitOdometer(previousFormatted, nextFormatted, animateIncrease) {
        const wrapper = document.createElement("span");
        wrapper.className = "metric-odometer";
        wrapper.setAttribute("aria-hidden", "true");

        const previousPadded = previousFormatted.padStart(nextFormatted.length, " ").slice(-nextFormatted.length);
        const animations = [];

        for (let index = 0; index < nextFormatted.length; index += 1) {
            const previousCharacter = previousPadded[index];
            const nextCharacter = nextFormatted[index];
            if (!isDigitCharacter(previousCharacter) || !isDigitCharacter(nextCharacter) || previousCharacter === nextCharacter) {
                const staticNode = document.createElement("span");
                staticNode.className = "metric-odometer-static";
                staticNode.textContent = nextCharacter;
                wrapper.appendChild(staticNode);
                continue;
            }

            const slotNode = document.createElement("span");
            slotNode.className = `metric-odometer-slot ${animateIncrease ? "is-increase" : "is-decrease"}`;
            const trackNode = document.createElement("span");
            trackNode.className = "metric-odometer-track";
            const nextNode = document.createElement("span");
            nextNode.className = "metric-odometer-value";
            nextNode.textContent = nextCharacter;
            const previousNode = document.createElement("span");
            previousNode.className = "metric-odometer-value is-leaving";
            previousNode.textContent = previousCharacter;

            // A higher number rolls down from above, a lower one up from below
            trackNode.append(...(animateIncrease ? [nextNode, previousNode] : [previousNode, nextNode]));
            slotNode.appendChild(trackNode);
            wrapper.appendChild(slotNode);
            animations.push({ slotNode: slotNode, trackNode: trackNode });
        }

        return { wrapper: wrapper, animations: animations };
    }

    function setAnimatedNumber(element, value, animate, decimals) {
        const target = Number(value) || 0;
        const scaledFactor = Math.pow(10, decimals);
        const nextValue = Math.round(target * scaledFactor);
        const previousValue = Number(element.dataset.rawValue || nextValue);
        element.dataset.rawValue = String(nextValue);
        const format = decimals > 0 ? formatRate : formatInteger;
        const unit = element.dataset.unit || "";
        const formatted = format(target) + unit;
        clearAnimationHandle(element);

        const animateIncrease = nextValue > previousValue;
        const odometer = buildDigitOdometer(format(previousValue / scaledFactor) + unit, formatted, animateIncrease);
        if (!animate || reducedMotion.matches || !odometer.animations.length) {
            if (element.textContent !== formatted) {
                element.textContent = formatted;
            }
            return;
        }

        // Screen readers skip the rolling digits and read this instead
        const spoken = document.createElement("span");
        spoken.className = "visually-hidden";
        spoken.textContent = formatted;
        element.replaceChildren(odometer.wrapper, spoken);

        const handle = { frames: [], timeout: 0 };
        const firstFrame = window.requestAnimationFrame(function () {
            const secondFrame = window.requestAnimationFrame(function () {
                odometer.animations.forEach(function (animation, index) {
                    animation.trackNode.style.transitionDelay = `${Math.min(index * 28, 140)}ms`;
                    animation.slotNode.classList.add("is-animating");
                });
            });
            handle.frames.push(secondFrame);
        });
        handle.frames.push(firstFrame);
        handle.timeout = window.setTimeout(function () {
            element.textContent = formatted;
            animationHandles.delete(element);
        }, 620);
        animationHandles.set(element, handle);
    }

    function setAnimatedInteger(elements, value, animate) {
        elements.forEach(function (element) {
            setAnimatedNumber(element, value, animate, 0);
        });
    }

    function setRateField(elements, value, animate) {
        elements.forEach(function (element) {
            setAnimatedNumber(element, value, animate, 2);
        });
    }

    function ensureEndpointRow(entry) {
        const key = `${entry.endpoint}\u0000${entry.agent}`;
        let row = rowCache.get(key);
        if (row) {
            return row;
        }
        row = endpointRow.content.firstElementChild.cloneNode(true);
        row.querySelectorAll('[data-role="agent"]').forEach(function (element) {
            element.textContent = String(entry.agent || "");
        });

        // Long addresses may break after a slash
        const address = row.querySelector('[data-role="endpoint"]');
        String(entry.endpoint || "").split("/").forEach(function (part, index) {
            if (index > 0) {
                address.append("/", document.createElement("wbr"));
            }
            address.append(part);
        });

        rowCache.set(key, row);
        return row;
    }

    function applyEndpointRows(entries, animate) {
        noTraffic.hidden = entries.length > 0;
        const rows = entries.map(function (entry) {
            const row = ensureEndpointRow(entry);
            ["requestsLast10s", "requestsLast60s", "requestsToday", "totalSinceStart"].forEach(function (role) {
                setAnimatedInteger(row.querySelectorAll(`[data-role="${role}"]`), entry[role], animate);
            });
            return row;
        });

        // Rows that did not move stay untouched, otherwise a text selection would be lost every second
        rows.forEach(function (row, index) {
            if (endpointRows.children[index] !== row) {
                endpointRows.insertBefore(row, endpointRows.children[index] || null);
            }
        });
        while (endpointRows.children.length > rows.length) {
            endpointRows.lastElementChild.remove();
        }
        rowCache.forEach(function (row, key) {
            if (!row.isConnected) {
                rowCache.delete(key);
            }
        });
    }

    function applySnapshot(snapshot, animate) {
        const publicApi = snapshot.publicApi || {};
        const clientApi = snapshot.clientApi || {};
        const internalApi = snapshot.internalApi || {};
        const marketguardPlayers = snapshot.marketguardPlayers || {};
        const entries = Array.isArray(snapshot.entries) ? snapshot.entries : [];

        setAnimatedInteger(fields.totalToday, snapshot.totalToday, animate);
        setAnimatedInteger(fields.total10s, snapshot.totalLast10s, animate);
        setAnimatedInteger(fields.total60s, snapshot.totalLast60s, animate);
        setAnimatedInteger(fields.totalAllTime, snapshot.totalSinceStart, animate);

        setAnimatedInteger(fields.publicToday, publicApi.requestsToday, animate);
        setAnimatedInteger(fields.public10s, publicApi.requestsLast10s, animate);
        setRateField(fields.publicRps, publicApi.requestsPerSecond10s, animate);
        setAnimatedInteger(fields.public60s, publicApi.requestsLast60s, animate);
        setAnimatedInteger(fields.publicTotal, publicApi.totalSinceStart, animate);

        setAnimatedInteger(fields.clientToday, clientApi.requestsToday, animate);
        setAnimatedInteger(fields.client10s, clientApi.requestsLast10s, animate);
        setRateField(fields.clientRps, clientApi.requestsPerSecond10s, animate);
        setAnimatedInteger(fields.client60s, clientApi.requestsLast60s, animate);
        setAnimatedInteger(fields.clientTotal, clientApi.totalSinceStart, animate);

        setAnimatedInteger(fields.internalToday, internalApi.requestsToday, animate);
        setAnimatedInteger(fields.internal10s, internalApi.requestsLast10s, animate);
        setRateField(fields.internalRps, internalApi.requestsPerSecond10s, animate);
        setAnimatedInteger(fields.internal60s, internalApi.requestsLast60s, animate);
        setAnimatedInteger(fields.internalTotal, internalApi.totalSinceStart, animate);

        setRateField(fields.playersCacheHitRate, Number(marketguardPlayers.cacheHitRate || 0) * 100, animate);
        setRateField(fields.playersAverageResponseMs, marketguardPlayers.averageResponseMilliseconds, animate);
        setAnimatedInteger(fields.playersActiveUpstreamLoads, marketguardPlayers.activeUpstreamLoads, animate);
        setAnimatedInteger(fields.playersCoalescedWaiters, marketguardPlayers.coalescedWaiters, animate);
        setAnimatedInteger(fields.playersUpstreamFailures, marketguardPlayers.upstreamFailures, animate);

        applyEndpointRows(entries, animate);
        connectionState.querySelector("[data-api-down]").hidden = snapshot.apiAnswers;
    }

    try {
        applySnapshot(JSON.parse(initialSnapshotRaw), false);
    } catch (error) {}

    if (!streamUrl || typeof window.EventSource !== "function") {
        return;
    }

    let eventSource = null;
    let reconnectTimer = 0;

    function showConnected(connected) {
        connectionState.querySelector(".chip-green").hidden = !connected;
        connectionState.querySelector(".chip-gold").hidden = connected;
    }

    function clearReconnectTimer() {
        if (reconnectTimer) {
            window.clearTimeout(reconnectTimer);
            reconnectTimer = 0;
        }
    }

    function scheduleReconnect() {
        if (reconnectTimer) {
            return;
        }
        reconnectTimer = window.setTimeout(function () {
            reconnectTimer = 0;
            connectStream();
        }, 1500);
    }

    function connectStream() {
        clearReconnectTimer();
        if (eventSource) {
            eventSource.close();
        }
        eventSource = new EventSource(streamUrl, { withCredentials: true });

        eventSource.addEventListener("open", function () {
            showConnected(true);
        });

        eventSource.addEventListener("snapshot", function (event) {
            try {
                applySnapshot(JSON.parse(event.data || "{}"), true);
            } catch (error) {}
        });

        eventSource.addEventListener("error", function () {
            if (!eventSource || eventSource.readyState === window.EventSource.OPEN) {
                return;
            }
            showConnected(false);
            eventSource.close();
            scheduleReconnect();
        });
    }

    connectStream();
})();
