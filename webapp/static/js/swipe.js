// Swipe left on a row to show its action button, like iOS Mail.
// Markup: <div class="swipe" data-swipe-row> <button class="swipe-del"> <a class="row"> </div>
// Returns a function that closes the open row.
window.swipeRows = function (rows) {
  var W = 88, open = null;
  function setX(r, x, anim) {
    var a = r.querySelector(".row");
    a.style.transition = anim ? "transform .2s ease" : "none";
    a.style.transform = x ? "translateX(" + x + "px)" : "";
    r.classList.toggle("showing", x < 0);
  }
  function close(r) { if (r) { setX(r, 0, true); r.classList.remove("open"); } if (open === r) open = null; }
  rows.forEach(function (r) {
    var a = r.querySelector(".row"), sx = 0, sy = 0, base = 0, x = 0, mode = null;
    r.addEventListener("touchstart", function (e) {
      if (open && open !== r) close(open);
      var t = e.touches[0]; sx = t.clientX; sy = t.clientY; mode = null;
      base = r.classList.contains("open") ? -W : 0; x = base;
    }, { passive: true });
    r.addEventListener("touchmove", function (e) {
      var t = e.touches[0], dx = t.clientX - sx, dy = t.clientY - sy;
      if (!mode) {
        if (Math.abs(dx) < 8 && Math.abs(dy) < 8) return;
        mode = Math.abs(dx) > Math.abs(dy) ? "x" : "y";
      }
      if (mode !== "x") return;
      e.preventDefault();
      x = Math.min(0, Math.max(-W * 1.3, base + dx));
      setX(r, x, false);
    }, { passive: false });
    r.addEventListener("touchend", function () {
      if (mode !== "x") return;
      if (x < -W / 2) { setX(r, -W, true); r.classList.add("open"); open = r; } else close(r);
      r._swiped = Date.now();
    });
    // A swipe isn't a tap; and tapping an open row closes it.
    a.addEventListener("click", function (e) {
      if ((r._swiped && Date.now() - r._swiped < 400) || r.classList.contains("open")) {
        e.preventDefault(); close(r);
      }
    });
  });
  return function (r) { close(r === undefined ? open : r); };
};
