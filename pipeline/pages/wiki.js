// A marked passage opens the facts read from it, copied from the list above the text.
const pop = document.getElementById("pop");
if (pop) document.addEventListener("click", event => {
  if (pop.contains(event.target)) return;
  const mark = event.target.closest("mark.q");
  pop.hidden = !mark;
  if (!mark) return;
  const listed = document.querySelectorAll("ol.facts > li");
  pop.replaceChildren(...mark.dataset.facts.split(" ").map(n => {
    const line = document.createElement("p");
    line.append(listed[n - 1].firstElementChild.cloneNode(true));
    return line;
  }));
  pop.style.left = Math.min(event.pageX, Math.max(document.documentElement.clientWidth - pop.offsetWidth - 16, 16)) + "px";
  pop.style.top = event.pageY + 16 + "px";
});

// A search takes a few seconds, so its box says that it is under way.
for (const form of document.querySelectorAll("form.search")) form.addEventListener("submit", () => {
  document.title = "Searching…";
  document.body.style.cursor = "progress";
});

// The contents beside a text open at the section being read.
const at = document.querySelector(".toc .at");
if (at) at.parentElement.scrollTop = at.offsetTop - at.parentElement.offsetTop - 60;
