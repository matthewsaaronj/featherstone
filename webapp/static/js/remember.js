// "Make it yours": tap two words to pick the core phrase; add and remove tags.
(function () {
  var form = document.querySelector("[data-remember]");
  if (!form) return;

  // ----- core phrase -----
  var words = Array.prototype.slice.call(form.querySelectorAll("[data-w]"));
  var first = form.querySelector("[data-first]"), last = form.querySelector("[data-last]");
  var note = form.querySelector("[data-phrase]"), clear = form.querySelector("[data-clear]");
  var a = first.value === "" ? null : +first.value, b = last.value === "" ? null : +last.value;

  function paintPhrase() {
    if (!note) return;
    var end = b === null ? a : b;
    words.forEach(function (w, i) {
      var on = a !== null && i >= a && i <= end;
      w.classList.toggle("on", on);
      w.classList.toggle("edge", on && (i === a || i === end));
    });
    first.value = a === null ? "" : a;
    last.value = end === null ? "" : end;     // one word alone is a phrase too
    clear.hidden = a === null;
    if (a === null) note.textContent = "Tap the first word, then the last word, in the text above.";
    else if (b === null) note.textContent = "Now tap the last word.";
    else {
      var text = words.slice(a, b + 1).map(function (w) { return w.textContent; }).join(" ");
      note.textContent = "“" + text.replace(/^[\s,;:.\u2014-]+|[\s,;:\u2014-]+$/g, "") + "” · " + (b - a + 1) +
        (b === a ? " word" : " words") + ". Tap any word to start over.";
    }
  }
  function tap(i) {
    if (a === null || b !== null) { a = i; b = null; }
    else if (i < a) { b = a; a = i; }
    else b = i;
    paintPhrase();
  }
  words.forEach(function (w, i) {
    w.addEventListener("click", function () { tap(i); });
    w.addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); tap(i); }
    });
  });
  if (clear) clear.addEventListener("click", function () { a = b = null; paintPhrase(); });
  paintPhrase();

  // ----- tags -----
  var all = JSON.parse(form.dataset.tags || "[]");
  var have = form.querySelector("[data-have]"), suggest = form.querySelector("[data-suggest]");
  var input = form.querySelector("[data-tag-input]");
  var mine = Array.prototype.map.call(have.querySelectorAll("input"), function (i) { return i.value; });

  function same(x, y) { return x.toLowerCase() === y.toLowerCase(); }
  function has(list, name) { return list.some(function (t) { return same(t, name); }); }
  function chip(label, cls, go) {
    var el = document.createElement("button");
    el.type = "button"; el.className = cls; el.textContent = label;
    el.addEventListener("click", go);
    return el;
  }
  function add(name) {
    name = name.replace(/\s+/g, " ").trim();
    if (!name) return;
    var known = all.filter(function (t) { return same(t, name); })[0];
    if (!has(mine, name)) mine.push(known || name);
    input.value = "";
    paintTags();
  }
  function paintTags() {
    have.textContent = "";
    mine.forEach(function (t) {
      var el = chip(t + " ×", "tag", function () {
        mine = mine.filter(function (x) { return x !== t; }); paintTags();
      });
      el.setAttribute("aria-label", "Remove " + t);
      var field = document.createElement("input");
      field.type = "hidden"; field.name = "tag"; field.value = t;
      have.appendChild(el); have.appendChild(field);
    });
    var typed = input.value.replace(/\s+/g, " ").trim();
    suggest.textContent = "";
    all.filter(function (t) { return !has(mine, t) && t.toLowerCase().indexOf(typed.toLowerCase()) >= 0; })
      .slice(0, typed ? 6 : 8)
      .forEach(function (t) { suggest.appendChild(chip("+ " + t, "tag new", function () { add(t); })); });
    if (typed && !has(all, typed) && !has(mine, typed)) {
      suggest.appendChild(chip("Create “" + typed + "”", "tag new", function () { add(typed); }));
    }
  }
  input.addEventListener("input", paintTags);
  input.addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); add(input.value); }
  });
  paintTags();
})();
