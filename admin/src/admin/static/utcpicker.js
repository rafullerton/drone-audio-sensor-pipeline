/* A UTC time picker that is 24-hour on every browser.
 *
 * `<input type="datetime-local">` cannot be used: a browser renders it in ITS
 * OWN locale, so a US machine shows AM/PM, and no attribute overrides that —
 * `lang="en-GB"` was tried and does nothing in Chrome. Plain typed text avoids
 * the problem but takes the picker away, which is worse for the common case of
 * "show me around this time".
 *
 * So: a native date input (a calendar has no AM/PM to get wrong) plus explicit
 * hour/minute/second selects. Everything here is UTC and labelled as such —
 * a native picker would silently mean local time as well.
 *
 *   UTCPicker.attach(el, {seconds: true, onchange: fn})  ->  handle
 *     handle.value()      "YYYY-MM-DD HH:MM:SS"  ("" if no date chosen)
 *     handle.setValue(s)  accepts "YYYY-MM-DD HH:MM[:SS]" or the same with "T"
 *     handle.setNow()     current UTC
 */
(function (root) {
  "use strict";

  function pad(n) { return (n < 10 ? "0" : "") + n; }

  function opts(count, selected) {
    var s = "";
    for (var i = 0; i < count; i++) {
      s += '<option value="' + pad(i) + '"' + (i === selected ? " selected" : "") +
           ">" + pad(i) + "</option>";
    }
    return s;
  }

  function attach(host, cfg) {
    cfg = cfg || {};
    var withSeconds = cfg.seconds !== false;
    var now = new Date();

    host.classList.add("utcpick");
    host.innerHTML =
      '<input type="date" class="utcpick-date">' +
      '<span class="utcpick-clock">' +
        '<select class="utcpick-hh">' + opts(24, now.getUTCHours()) + "</select>" +
        '<i>:</i><select class="utcpick-mm">' + opts(60, now.getUTCMinutes()) + "</select>" +
        (withSeconds ? '<i>:</i><select class="utcpick-ss">' + opts(60, 0) + "</select>" : "") +
      "</span>" +
      '<button type="button" class="utcpick-now" title="Jump to the current UTC time">now</button>' +
      '<span class="utcpick-tz">UTC</span>';

    var dateEl = host.querySelector(".utcpick-date"),
        hhEl = host.querySelector(".utcpick-hh"),
        mmEl = host.querySelector(".utcpick-mm"),
        ssEl = host.querySelector(".utcpick-ss");

    function value() {
      if (!dateEl.value) return "";
      return dateEl.value + " " + hhEl.value + ":" + mmEl.value +
             ":" + (ssEl ? ssEl.value : "00");
    }

    function setValue(s) {
      // Accepts the "T" the forms ship with and the space a person would type.
      var m = /^\s*(\d{4}-\d{2}-\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/.exec(s || "");
      if (!m) return false;
      dateEl.value = m[1];
      hhEl.value = m[2];
      mmEl.value = m[3];
      if (ssEl) ssEl.value = m[4] || "00";
      return true;
    }

    function setNow() {
      var d = new Date();
      setValue(d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" +
               pad(d.getUTCDate()) + " " + pad(d.getUTCHours()) + ":" +
               pad(d.getUTCMinutes()) + ":" + pad(d.getUTCSeconds()));
    }

    var fire = cfg.onchange || function () {};
    [dateEl, hhEl, mmEl, ssEl].forEach(function (el) {
      if (el) el.addEventListener("change", function () { fire(value()); });
    });
    host.querySelector(".utcpick-now").addEventListener("click", function () {
      setNow();
      fire(value());
    });

    return {value: value, setValue: setValue, setNow: setNow, dateEl: dateEl};
  }

  root.UTCPicker = {attach: attach};
})(window);
