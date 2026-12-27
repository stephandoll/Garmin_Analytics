// --- Page --------------------------------------------------------------------

const opening = createOpening();

function choose(sport) {
  chosen = sport;
  for (const button of document.querySelectorAll(".switch, .filter button")) {
    button.setAttribute("aria-pressed", (button.dataset.sport ?? null) === chosen);
  }
  opening.choose();
  drawDays();
}

function fillPage() {
  const { totals } = data;
  const miles = unit.distance === "mi" ? "Miles" : "Kilometers";
  $("#opening .unit").textContent = `${unit.distanceWord} in ${data.year}`;
  const heads = {
    year: [totals.all.days, "days out"],
    cycling: [totals.cycling?.distance, `${unit.distanceWord} by bike`],
    running: [totals.running?.distance, `${unit.distanceWord} running`],
    hiking: [totals.hiking?.distance, `${unit.distanceWord} hiking`],
    walking: [totals.walking?.distance, `${unit.distanceWord} walking`],
  };
  for (const [id, [number, words]] of Object.entries(heads)) {
    const section = document.getElementById(id);
    if (number === undefined) {
      section.remove();
      continue;
    }
    if (id !== "year") section.dataset.sport = id;
    setHuge(section, whole(number));
    $(".unit", section).textContent = words;
    $(".lede", section).textContent = data.text[id];
  }
  if (data.tours.length) $("#tours").dataset.sport = "cycling";
  else $("#tours").remove();

  $("#year figcaption").textContent = `Each circle is a day, sized by ${unit.distanceWord}`;
  if (totals.cycling) {
    const since = data.race.years[0].year;
    $("#cycling figcaption").textContent = `${miles} through the year${since < data.year ? `, against every year back to ${since}` : ""}`;
    $("#cycling .lengths figcaption").textContent = `All ${whole(totals.cycling.count)} rides, longest first`;
  }
  if (totals.hiking) $("#hiking figcaption").textContent = "Every hike at one scale, measured up from its lowest point. The bright line is your path.";
  if (totals.walking) $("#walking figcaption").textContent = "Every walk at the same scale, in date order";

  for (const sport of [null, ...SPORTS]) {
    const button = html("button", { type: "button", "data-sport": sport, "aria-pressed": sport === chosen }, sport ? LABEL[sport] : "All sports");
    button.addEventListener("click", () => choose(sport));
    $("#year .filter").append(button);
  }

  const names = { year: "The year", tours: "Tours", ...LABEL };
  const links = new Map();
  for (const section of document.querySelectorAll("main > .band")) {
    const link = html("a", { href: `#${section.id}` }, names[section.id]);
    links.set(section, link);
    $(".bar-links").append(link);
  }
  const spotter = new IntersectionObserver(
    (entries) => {
      for (const { target, isIntersecting } of entries) {
        if (isIntersecting) links.get(target).setAttribute("aria-current", "true");
        else links.get(target).removeAttribute("aria-current");
      }
    },
    { rootMargin: "-50% 0px -50% 0px" },
  );
  for (const section of links.keys()) spotter.observe(section);

  $(".foot-date").textContent = `Garmin data from January 1 to ${longDate(LAST_DAY)}, ${data.year}.`;
}

/** Night ride lights its marks with gradients, which CSS picks up by name. */
function addLights() {
  const stop = (offset, color, opacity = 1) => svg("stop", { offset, style: `stop-color: ${color}; stop-opacity: ${opacity}` });
  const defs = svg("defs");
  for (const sport of SPORTS) {
    const light = `var(--${sport})`;
    defs.append(
      svg("radialGradient", { id: `lamp-${sport}` }, stop(0, "#fff"), stop(0.16, "#fff"), stop(0.4, light), stop(0.52, light, 0.5), stop(1, light, 0)),
      svg("linearGradient", { id: `beam-${sport}`, x2: 0, y2: 1 }, stop(0, "#fff"), stop(0.04, light), stop(1, light, 0.06)),
      svg("linearGradient", { id: `sweep-${sport}` }, stop(0, light, 0.4), stop(0.75, light), stop(1, "#fff")),
      svg("linearGradient", { id: `dusk-${sport}`, x2: 0, y2: 1 }, stop(0.1, light, 0), stop(1, light, 0.42)),
    );
  }
  document.body.append(svg("svg", { class: "unseen", "aria-hidden": "true" }, defs));
}

function drawCharts() {
  drawDays();
  if (data.totals.cycling) {
    drawRace();
    drawRides();
  }
  if (data.tours.length) drawTours();
  if (data.totals.running) {
    drawArt($("#running"), "running");
    drawRuns();
  }
  if (data.totals.hiking) drawHikes();
  if (data.totals.walking) drawWalks();
}

// --- Look --------------------------------------------------------------------

const LOOK_KEY = "year-review-look";

function savedLook() {
  try {
    return localStorage.getItem(LOOK_KEY);
  } catch {
    return null; // Some browsers block storage for local files.
  }
}

function setLook(look) {
  root.dataset.look = look;
  for (const input of document.querySelectorAll(".looks input")) input.checked = input.value === look;
}

function switchLook(look, origin) {
  try {
    localStorage.setItem(LOOK_KEY, look);
  } catch {
    // The look still changes. It just will not be remembered.
  }
  const apply = () => {
    setLook(look);
    opening.refresh();
    drawCharts(); // Numerals change width, and the wall of walks flows around them.
  };
  if (!document.startViewTransition || calm.matches) return apply();
  const reach = Math.hypot(Math.max(origin.x, innerWidth - origin.x), innerHeight);
  document.startViewTransition(apply).ready.then(() => {
    const circle = (radius) => `circle(${radius}px at ${origin.x}px ${origin.y}px)`;
    root.animate(
      { clipPath: [circle(0), circle(reach)] },
      { duration: 750, easing: "cubic-bezier(0.4, 0, 0.2, 1)", pseudoElement: "::view-transition-new(root)" },
    );
  });
}

for (const input of document.querySelectorAll(".looks input")) {
  input.addEventListener("change", () => {
    const { left, top, width, height } = input.parentElement.getBoundingClientRect();
    switchLook(input.value, { x: left + width / 2, y: top + height / 2 });
  });
}

if ((new URLSearchParams(location.search).get("look") ?? savedLook()) === "night") setLook("night");
addLights();
fillPage();
document.fonts.ready.then(() => {
  opening.begin();
  drawCharts();
});

let resizing = 0;
let lastWidth = innerWidth;
addEventListener("resize", () => {
  clearTimeout(resizing);
  resizing = setTimeout(() => {
    opening.refresh();
    if (innerWidth !== lastWidth) drawCharts();
    lastWidth = innerWidth;
  }, 150);
});
