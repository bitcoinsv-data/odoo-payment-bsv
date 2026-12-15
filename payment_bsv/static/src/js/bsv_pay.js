/* Payment page of the Bitcoin SV module: polling, timer, return to the shop, copy buttons. */
(function () {
    "use strict";

    var root = document.getElementById("bsv-pay");
    if (!root) {
        return;
    }

    // The pay block stays hidden by the style sheet until the script runs (the v-cloak attribute).
    var cloaked = document.getElementById("bsv-pay-block");
    if (cloaked) {
        cloaked.removeAttribute("v-cloak");
    }

    var statusUrl = root.getAttribute("data-status-url");
    var version = root.getAttribute("data-version");
    var pollSeconds = parseInt(root.getAttribute("data-poll"), 10) || 0;
    var expiresAt = parseInt(root.getAttribute("data-expires-at"), 10) || 0;
    var serverNow = parseInt(root.getAttribute("data-server-now"), 10) || Date.now();
    var clockOffset = Date.now() - serverNow;
    var expiryInfo = root.getAttribute("data-expiry-info") || "";
    var returnUrl = root.getAttribute("data-return-url") || "";
    var status = (version || "").split("/")[0];
    var copyText = root.getAttribute("data-copy-text") || "Copy";
    var copiedText = root.getAttribute("data-copied-text") || "Copied";
    var RETRY_MS = 15000;
    // The timer line shows in the last 5 minutes only. Screen reader users hear it at every
    // whole minute from 5:00, then at 0:30 and 0:10.
    var TIMER_SECONDS = 300;
    var RETURN_DELAY_MS = 5000;

    var pollTimer = null;
    var countdownTimer = null;
    var polling = false;
    var lastAnnounced = -1;
    var expiredCalled = false;

    function byId(id) {
        return document.getElementById(id);
    }

    // === Countdown ===

    function remainingSeconds() {
        return Math.max(0, Math.round((expiresAt - (Date.now() - clockOffset)) / 1000));
    }

    function clock(seconds) {
        var minutes = Math.floor(seconds / 60);
        var rest = seconds % 60;
        return (minutes < 10 ? "0" : "") + minutes + ":" + (rest < 10 ? "0" : "") + rest;
    }

    function announcementDue(seconds) {
        if (seconds <= 0 || seconds > TIMER_SECONDS) {
            return false;
        }
        return seconds === 30 || seconds === 10 || seconds % 60 === 0;
    }

    function tickCountdown() {
        var element = root.querySelector("[data-bsv-countdown]");
        if (!element || !expiresAt) {
            return;
        }
        var left = remainingSeconds();
        element.textContent = clock(left);
        var line = element.parentNode;
        if (line) {
            line.hidden = left >= TIMER_SECONDS;
        }
        if (left !== lastAnnounced && announcementDue(left)) {
            lastAnnounced = left;
            var announcer = byId("bsv-announcer");
            if (announcer && expiryInfo) {
                announcer.textContent = expiryInfo + " " + clock(left);
            }
        }
        if (left === 0) {
            // An expired invoice offers no payment: the pay block goes at once, without waiting
            // for the answer of the server. An answer that lands after 00:00 and writes it back is
            // cleared at the next tick, because apply() ends with this function.
            var block = byId("bsv-pay-block");
            if (block && block.innerHTML.trim() !== "") {
                var key = focusKey();
                replace("bsv-pay-block", "");
                restoreFocus(key);
            }
            if (!expiredCalled) {
                expiredCalled = true;
                poll();
            }
        }
    }

    function startCountdown() {
        if (countdownTimer || !expiresAt) {
            return;
        }
        tickCountdown();
        countdownTimer = window.setInterval(tickCountdown, 1000);
    }

    // === Polling ===

    function schedule(milliseconds) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
        if (pollSeconds > 0 && !document.hidden) {
            pollTimer = window.setTimeout(poll, milliseconds === undefined ? pollSeconds * 1000 : milliseconds);
        }
    }

    function replace(id, html) {
        var element = byId(id);
        if (element && typeof html === "string") {
            element.innerHTML = html;
        }
    }

    // The pay block and the actions are written again at each change. A customer who works
    // with the keyboard keeps the place: the same control gets the focus back.
    var FOCUS_CONTAINERS = ["bsv-pay-block", "bsv-actions"];

    function focusKey() {
        var active = document.activeElement;
        for (var i = 0; i < FOCUS_CONTAINERS.length; i += 1) {
            var container = byId(FOCUS_CONTAINERS[i]);
            if (!container || !active || !container.contains(active)) {
                continue;
            }
            var control = active;
            var selector = null;
            if (active.classList.contains("bsv-fallback")) {
                // The field that Copy by hand opens: the Copy button before it takes the focus.
                control = active.previousElementSibling;
            }
            if (!control) {
                return {container: container.id, selector: null, index: 0};
            }
            if (control.hasAttribute("data-bsv-copy")) {
                selector = "[data-bsv-copy]";
            } else if (control.tagName === "A") {
                selector = "a";
            }
            var list = selector ? Array.prototype.slice.call(container.querySelectorAll(selector)) : [];
            return {container: container.id, selector: selector, index: list.indexOf(control)};
        }
        return null;
    }

    function restoreFocus(key) {
        if (!key) {
            return;
        }
        var container = byId(key.container);
        var target = null;
        if (container && key.selector && key.index >= 0) {
            target = container.querySelectorAll(key.selector)[key.index] || null;
        }
        if (!target) {
            // The control is gone (the status changed): the status line takes the focus.
            target = byId("bsv-status");
        }
        if (target) {
            target.focus();
        }
    }

    // The part-paid lines sit in the pay block, which is not a live region. A new part payment, or one
    // that lowers the amount still due, is spoken through the announcer.
    function announcePartial(oldDue) {
        var heading = root.querySelector("#bsv-pay-block .bsv-status-title");
        var due = root.querySelector("#bsv-pay-block .bsv-still-due");
        var announcer = byId("bsv-announcer");
        if (!due || !heading || !announcer) {
            return;
        }
        var newDue = due.textContent.trim();
        if (newDue && newDue !== oldDue) {
            announcer.textContent = heading.textContent.trim() + " " + newDue;
        }
    }

    function apply(answer) {
        if (typeof answer.html !== "string") {
            return;
        }
        var key = focusKey();
        var before = root.querySelector("#bsv-pay-block .bsv-still-due");
        var oldDue = before ? before.textContent.trim() : "";
        replace("bsv-status", answer.html);
        replace("bsv-pay-block", answer.pay);
        replace("bsv-details-body", answer.details);
        replace("bsv-actions", answer.actions);
        restoreFocus(key);
        announcePartial(oldDue);
        tickCountdown();
    }

    // The page goes back to the shop by itself 5 seconds after it sees the change to Settled.
    function returnWhenSettled(newStatus) {
        var settledNow = newStatus === "settled" && status !== "settled";
        status = newStatus;
        if (settledNow && returnUrl) {
            window.setTimeout(function () {
                window.location.href = returnUrl;
            }, RETURN_DELAY_MS);
        }
    }

    function poll() {
        window.clearTimeout(pollTimer);
        pollTimer = null;
        if (polling || !statusUrl) {
            return;
        }
        polling = true;
        var url = statusUrl + (statusUrl.indexOf("?") === -1 ? "?" : "&") + "v=" + encodeURIComponent(version);
        window.fetch(url, {credentials: "same-origin", headers: {"Accept": "application/json"}})
            .then(function (response) {
                if (!response.ok) {
                    throw new Error("status " + response.status);
                }
                return response.json();
            })
            .then(function (answer) {
                polling = false;
                if (answer.v !== version) {
                    version = answer.v;
                    apply(answer);
                }
                returnWhenSettled(answer.status);
                pollSeconds = parseInt(answer.poll, 10) || 0;
                schedule();
            })
            .catch(function () {
                polling = false;
                if (pollSeconds > 0) {
                    schedule(RETRY_MS);
                }
            });
    }

    document.addEventListener("visibilitychange", function () {
        if (document.hidden) {
            window.clearTimeout(pollTimer);
            pollTimer = null;
        } else if (pollSeconds > 0) {
            poll();
        }
    });

    // === Copy buttons ===

    function announce(text) {
        var live = byId("bsv-copied");
        if (live) {
            live.textContent = text;
            window.setTimeout(function () {
                live.textContent = "";
            }, 2000);
        }
    }

    function copyByHand(value, button) {
        var input = button.nextElementSibling;
        if (!input || !input.classList.contains("bsv-fallback")) {
            input = document.createElement("input");
            input.type = "text";
            input.readOnly = true;
            input.className = "form-control bsv-fallback";
            input.setAttribute("aria-label", button.getAttribute("aria-label") || copyText);
            button.parentNode.insertBefore(input, button.nextSibling);
        }
        input.value = value;
        input.focus();
        input.select();
    }

    function copied(button) {
        var label = button.querySelector("span") || button;
        var previous = button.getAttribute("data-bsv-label") || label.textContent;
        button.setAttribute("data-bsv-label", previous);
        label.textContent = copiedText;
        announce(copiedText);
        window.setTimeout(function () {
            label.textContent = previous;
            button.removeAttribute("data-bsv-label");
        }, 2000);
    }

    function copy(button) {
        var value = button.getAttribute("data-bsv-copy");
        if (value === null) {
            return;
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(value).then(function () {
                copied(button);
            }, function () {
                copyByHand(value, button);
            });
        } else {
            copyByHand(value, button);
        }
    }

    root.addEventListener("click", function (event) {
        var target = event.target;
        var copyButton = target.closest ? target.closest("[data-bsv-copy]") : null;
        if (copyButton) {
            copy(copyButton);
            return;
        }
    });

    startCountdown();
    schedule();
})();
