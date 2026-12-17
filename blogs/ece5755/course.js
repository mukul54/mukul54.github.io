// Builds the chapter sidebar, the in-page contents box and the prev/next links.
const CHAPTERS = [
  { file: "index.html", num: "", title: "Course home" },
  { group: "Lectures" },
  { file: "01-foundations.html", num: "1", title: "Trends, ISAs and performance" },
  { file: "02-pipelining.html", num: "2", title: "Processors and pipelining" },
  { file: "03-ilp.html", num: "3", title: "Branch prediction, speculation and out-of-order" },
  { file: "04-caches.html", num: "4", title: "Memory hierarchy and caches" },
  { file: "05-vm-dram.html", num: "5", title: "Virtual memory and DRAM" },
  { file: "06-multicore.html", num: "6", title: "Parallelism, multicore and interconnects" },
  { file: "07-coherence-consistency.html", num: "7", title: "Coherence, consistency and synchronization" },
  { file: "08-gpus-cuda.html", num: "8", title: "GPUs and CUDA" },
  { file: "09-accelerators-datacenters.html", num: "9", title: "Accelerators and datacenters" },
  { group: "Practice" },
  { file: "labs.html", num: "L", title: "Labs 1 to 5" },
  { file: "cheatsheet.html", num: "C", title: "Cheatsheet" },
];

(function () {
  const here = location.pathname.split("/").pop() || "index.html";
  const pages = CHAPTERS.filter((c) => c.file);

  const side = document.getElementById("sidebar");
  if (side) {
    let html = '<a class="back-link" href="../../course-notes.html">&larr; Course notes</a>' +
      '<div class="course-title">Modern Computer Systems and Architecture</div>' +
      '<div class="course-sub">Cornell ECE 5755, Fall 2026</div><ol>';
    for (const c of CHAPTERS) {
      if (c.group) { html += `<li class="group">${c.group}</li>`; continue; }
      const cur = c.file === here ? ' class="current"' : "";
      html += `<li><a href="${c.file}"${cur}><span class="num">${c.num}</span>${c.title}</a></li>`;
    }
    side.innerHTML = html + "</ol>";
  }

  const toc = document.getElementById("toc");
  if (toc) {
    const heads = document.querySelectorAll("article h2");
    let items = "";
    heads.forEach((h) => {
      if (!h.id) h.id = h.textContent.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/(^-|-$)/g, "");
      items += `<li><a href="#${h.id}">${h.textContent}</a></li>`;
    });
    toc.innerHTML = '<div class="toc-title">On this page</div><ol>' + items + "</ol>";
  }

  const pager = document.getElementById("pager");
  if (pager) {
    const i = pages.findIndex((c) => c.file === here);
    const prev = pages[i - 1], next = pages[i + 1];
    pager.innerHTML =
      (prev ? `<a href="${prev.file}"><span class="label">Previous</span>${prev.title}</a>` : "<span></span>") +
      (next ? `<a href="${next.file}" style="text-align:right"><span class="label">Next</span>${next.title}</a>` : "<span></span>");
  }
})();
