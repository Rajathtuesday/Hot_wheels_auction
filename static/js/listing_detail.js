// static/js/listing_detail.js
// Everything interactive on the listing-detail page: the live closing-time
// countdown, the photo lightbox, and the bid-submission form. Consolidated
// out of an inline <script> block that used to live directly in
// listing_detail.html, per this project's "very good folder structure"
// convention -- no behavior change from that move, only the countdown and
// the immediate-refresh-after-bid fix below are new.

// --- Live countdown -------------------------------------------------------
// Reads data-closing-time fresh off the DOM on every tick (not cached once
// at page load) specifically so it self-corrects the moment htmx swaps in
// a new _current_bid.html partial -- e.g. after a bid lands inside the
// anti-snipe window and the server pushes closing_time out by two minutes.
// No htmx event listener is needed for that: the next 1-second tick just
// sees the new attribute value.
(function () {
  function formatRemaining(ms) {
    if (ms <= 0) return "Auction closed";
    const totalSeconds = Math.floor(ms / 1000);
    const days = Math.floor(totalSeconds / 86400);
    const hours = Math.floor((totalSeconds % 86400) / 3600);
    const minutes = Math.floor((totalSeconds % 3600) / 60);
    const seconds = totalSeconds % 60;
    if (days > 0) return `closes in ${days}d ${hours}h`;
    if (hours > 0) return `closes in ${hours}h ${minutes}m`;
    if (minutes > 0) return `closes in ${minutes}m ${seconds}s`;
    return `closes in ${seconds}s`;
  }

  // The countdown reaching zero only updates the text in this one div --
  // the status badge and the "place a bid" section live in the surrounding
  // page, which htmx's polling never touches (only #current-bid and
  // #bid-history get swapped). Without a reload, someone who keeps a
  // listing's page open past its closing time would keep seeing a "Live"
  // badge and an active bid form indefinitely, even though the amount and
  // history below them are updating correctly.
  let reloadScheduled = false;

  function tick() {
    const countdownEl = document.querySelector("#current-bid .countdown");
    if (!countdownEl) return;
    const closingTime = new Date(countdownEl.dataset.closingTime).getTime();
    const remaining = closingTime - Date.now();
    const label = countdownEl.querySelector(".countdown-remaining");
    if (label) label.textContent = formatRemaining(remaining);
    countdownEl.classList.toggle("closing-soon", remaining > 0 && remaining < 5 * 60 * 1000);

    if (remaining <= 0 && !reloadScheduled) {
      reloadScheduled = true;
      // Wait for at least one more 7s htmx poll first -- that poll is what
      // actually closes the listing server-side (see
      // listings/views.py::_close_if_due_then_refetch), so reloading
      // immediately could still race ahead of it and reload too early.
      setTimeout(() => window.location.reload(), 8000);
    }
  }

  setInterval(tick, 1000);
  tick();
})();

// --- Photo lightbox --------------------------------------------------------
(function () {
  const gallery = document.getElementById("photo-gallery");
  const overlay = document.getElementById("lightbox");
  if (!gallery || !overlay) return;

  const urls = Array.from(gallery.querySelectorAll(".thumb")).map((el) => el.dataset.full);
  const overlayImg = overlay.querySelector("img");
  let currentIndex = 0;

  function show(index) {
    currentIndex = (index + urls.length) % urls.length;
    overlayImg.src = urls[currentIndex];
    overlay.classList.add("open");
  }

  gallery.querySelectorAll(".thumb").forEach((thumb, index) => {
    thumb.addEventListener("click", () => show(index));
  });
  overlay.querySelector(".lb-close").addEventListener("click", () => overlay.classList.remove("open"));
  overlay.querySelector(".lb-prev").addEventListener("click", () => show(currentIndex - 1));
  overlay.querySelector(".lb-next").addEventListener("click", () => show(currentIndex + 1));
  overlay.addEventListener("click", (event) => {
    if (event.target === overlay) overlay.classList.remove("open");
  });
  document.addEventListener("keydown", (event) => {
    if (!overlay.classList.contains("open")) return;
    if (event.key === "Escape") overlay.classList.remove("open");
    if (event.key === "ArrowLeft") show(currentIndex - 1);
    if (event.key === "ArrowRight") show(currentIndex + 1);
  });
})();

// --- Bid form ---------------------------------------------------------------
(function () {
  const form = document.getElementById("bid-form");
  if (!form) return;

  let bidToken = "";
  window.onBidTurnstile = function (token) { bidToken = token; };

  function getCookie(name) {
    const match = document.cookie.match("(^|;)\\s*" + name + "\\s*=\\s*([^;]+)");
    return match ? match.pop() : "";
  }

  // htmx.trigger(elt, "load") is a no-op here -- both #current-bid and
  // #bid-history are bound to "every 7s", not "load", so nothing is
  // listening for that event name. htmx.ajax() forces the same GET the
  // poll would eventually run, right now, instead of making the bidder
  // wait up to 7s to see their own bid reflected -- in either the amount
  // above or the history table below it.
  function refreshLivePartial(elementId) {
    const el = document.getElementById(elementId);
    htmx.ajax("GET", el.getAttribute("hx-get"), { target: "#" + elementId, swap: "innerHTML" });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    const amount = document.getElementById("bid-amount").value;
    const result = document.getElementById("bid-result");

    fetch(window.BID_ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
      body: JSON.stringify({ amount: amount, turnstile_token: bidToken }),
    })
      .then((r) => r.json().then((data) => ({ ok: r.ok, data })))
      .then(({ ok, data }) => {
        if (ok) {
          result.textContent = "Bid accepted!";
          result.className = "msg-success";
          refreshLivePartial("current-bid");
          refreshLivePartial("bid-history");
        } else {
          result.textContent = data.error || "Bid failed.";
          result.className = "msg-error";
        }
      });
  });
})();
