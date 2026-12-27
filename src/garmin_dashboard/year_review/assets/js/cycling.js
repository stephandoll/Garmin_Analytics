// --- Cycling: this year against the others, then every ride --------------------

function drawRace() {
  const box = $("#cycling .race");
  const { years, passed } = data.race;
  const width = box.clientWidth;
  const phone = width < 700;
  const height = phone ? 380 : clamp(420, width * 0.42, 620);
  const margin = { top: 52, right: phone ? 62 : 132, bottom: 30 };
  const edge = width - margin.right;
  const most = Math.max(...years.map(({ values }) => values.at(-1)));
  const x = (day) => (day / 364) * edge;
  const y = (distance) => height - margin.bottom - (distance / most) * (height - margin.top - margin.bottom);
  const current = years.at(-1);
  const picture = canvasOf(width, height, `Running total of ${unit.distanceWord} by bike`);

  const step = most > 2500 ? 1000 : most > 1000 ? 500 : most > 250 ? 100 : 25;
  for (let level = step; level < most; level += step) {
    picture.append(
      svg("line", { class: "grid", x1: 0, x2: edge, y1: y(level), y2: y(level) }),
      svg("text", { class: "axis", x: 0, y: y(level) - 5 }, whole(level)),
    );
  }
  picture.append(svg("line", { class: "ground", x1: 0, x2: edge, y1: y(0), y2: y(0) }));
  for (let month = 0; month < 12; month++) {
    const name = monthName(monthStart(month));
    picture.append(svg("text", { class: "axis", x: x(monthStart(month)), y: height - 8 }, phone ? name.slice(0, 1) : name));
  }

  const line = ({ values }) => linePath(values.map((distance, day) => [x(day), y(distance)]));
  for (const year of years.slice(0, -1)) {
    picture.append(svg("path", { class: `past${year.year === passed?.year ? " rival" : ""}`, d: line(year) }));
  }
  const now = [svg("path", { class: "now-glow", d: line(current) }), svg("path", { class: "now", d: line(current), pathLength: 1 })];
  const head = { x: x(current.values.length - 1), y: y(current.values.at(-1)) };
  const arrival = svg(
    "g",
    {},
    svg("circle", { class: "beam", cx: head.x, cy: head.y, r: phone ? 40 : 74 }),
    svg("circle", { class: "now-head", cx: head.x, cy: head.y, r: phone ? 7 : 10 }),
    svg("text", { class: "now-label", x: width, y: head.y - (phone ? 16 : 14), "text-anchor": "end" }, `${current.year}`),
  );
  if (!phone) {
    arrival.append(svg("text", { class: "now-total", x: width, y: head.y + 8, "text-anchor": "end" }, whole(current.values.at(-1))));
  }

  // Year labels at the right edge, nudged apart where totals are close.
  const labels = years
    .slice(0, -1)
    .map(({ year, values }) => ({ year, total: values.at(-1), from: y(values.at(-1)) }))
    .sort((a, b) => a.from - b.from);
  labels.forEach((label, i) => {
    label.y = Math.max(label.from, i ? labels[i - 1].y + 19 : head.y + (phone ? 4 : 30));
    const rival = label.year === passed?.year ? " rival" : "";
    picture.append(
      svg("path", { class: "leader", d: `M${edge + 3},${label.from}L${edge + 15},${label.y}` }),
      svg("text", { class: `past-label${rival}`, x: edge + 19, y: label.y + 5 }, String(label.year)),
    );
    if (!phone) {
      picture.append(svg("text", { class: `past-label${rival}`, x: width, y: label.y + 5, "text-anchor": "end" }, whole(label.total)));
    }
  });
  picture.append(...now, arrival);

  if (passed) {
    const spot = { x: x(passed.day), y: y(passed.distance) };
    const words = phone ? `Passed ${passed.year} on ${shortDate(passed.day)}` : `Passed all of ${passed.year} on ${longDate(passed.day)}`;
    picture.append(
      svg("circle", { class: "passed", cx: spot.x, cy: spot.y, r: phone ? 5 : 7 }),
      svg("text", { class: "passed-label", x: spot.x - (phone ? 6 : 12), y: spot.y - 20, "text-anchor": "end" }, words),
    );
  }

  // One reader covers the chart, because every date has a value for every year.
  const cursor = svg("line", { class: "cursor", y1: margin.top, y2: height - margin.bottom, visibility: "hidden" });
  const reader = svg(
    "g",
    { class: "mark", tabindex: 0, role: "img", "aria-label": "Compare years on any date. Use the left and right arrow keys." },
    svg("rect", { class: "hit", width: edge, height: height - margin.bottom }),
  );
  picture.append(cursor, reader);
  let day = Math.min(LAST_DAY, 364);
  const read = (next, point) => {
    day = clamp(0, next, 364);
    cursor.setAttribute("x1", x(day));
    cursor.setAttribute("x2", x(day));
    cursor.setAttribute("visibility", "visible");
    const rows = years
      .filter(({ values }) => day < values.length)
      .sort((a, b) => b.values[day] - a.values[day])
      .map(({ year, values }) => [String(year), `${whole(values[day])} ${unit.distance}`]);
    const corner = picture.getBoundingClientRect();
    showTip({ x: corner.left + x(day), y: (point ?? corner).y + 110, beside: true }, { title: longDate(day), rows });
  };
  const leave = () => {
    cursor.setAttribute("visibility", "hidden");
    hideTip();
  };
  const follow = (event) =>
    read(Math.round(((event.clientX - picture.getBoundingClientRect().left) / edge) * 364), { y: event.clientY });
  reader.addEventListener("pointermove", follow);
  reader.addEventListener("click", follow);
  reader.addEventListener("pointerleave", leave);
  reader.addEventListener("blur", leave);
  reader.addEventListener("keydown", (event) => {
    const move = { ArrowRight: 7, ArrowLeft: -7 }[event.key];
    if (!move) return;
    event.preventDefault();
    read(day + move);
  });
  box.replaceChildren(picture);

  whenSeen(box, () => {
    const options = { duration: 1900, easing: "cubic-bezier(0.45, 0, 0.35, 1)" };
    now[1].animate({ strokeDasharray: ["0 1", "1 0"] }, options);
    now[0].animate({ opacity: [0, 0, 1] }, options);
    arrival.animate({ opacity: [0, 0, 1] }, options);
  });
}

/** Run something once, when a chart first scrolls into view. */
function whenSeen(box, start) {
  if (calm.matches || box.dataset.seen) return;
  new IntersectionObserver((entries, observer) => {
    if (!entries.some((entry) => entry.isIntersecting)) return;
    observer.disconnect();
    box.dataset.seen = "yes";
    start();
  }).observe(box);
}

/** Draw one activity's route, fitted to its own small frame. */
function portrait(route, width, height, pad = 10) {
  const frame = svg("svg", { width, height, viewBox: `0 0 ${width} ${height}`, "aria-hidden": "true" });
  const d = routePath(route, projector(boundsOf(route), { x: pad, y: pad, width: width - pad * 2, height: height - pad * 2 }));
  frame.append(svg("path", { class: "halo", d }), svg("path", { class: "line", d }));
  return frame;
}

function drawRides() {
  const rides = inSport("cycling").filter((ride) => ride.distance).sort((a, b) => b.distance - a.distance);
  const box = $("#cycling .rides");
  const width = box.clientWidth;
  const phone = width < 700;
  const height = phone ? 220 : 400;
  const pitch = width / Math.max(rides.length, 40);
  const y = (distance) => height - (distance / rides[0].distance) * height;
  const picture = canvasOf(width, height, "Every ride, longest first");

  const marks = rides.map((ride, i) => ({
    about: () => describe(ride),
    node: svg(
      "g",
      {},
      svg("rect", { class: "needle", x: i * pitch, y: y(ride.distance), width: Math.max(1, pitch * 0.62), height: height - y(ride.distance) }),
      svg("rect", { class: "hit", x: i * pitch, width: pitch, height }),
    ),
  }));
  picture.append(...marks.map(({ node }) => node));

  const century = 100; // A century ride, in whichever unit is configured.
  const centuries = rides.filter((ride) => ride.distance >= century).length;
  if (centuries && centuries * pitch < width / 4) {
    const words = `${centuries} ${centuries === 1 ? "ride" : "rides"} over ${century} ${unit.distanceWord}`;
    const from = centuries * pitch;
    picture.append(
      svg("line", { class: "span", x1: from + 2, x2: from + (phone ? 20 : 30), y1: y(century), y2: y(century) }),
      svg("text", { class: "span-label", x: from + (phone ? 26 : 38), y: y(century) + 5 }, words),
    );
  }
  box.replaceChildren(picture);
  listen(marks);

  // The longest days fill the space that the short rides leave free, as many as fit.
  const gap = clamp(12, innerWidth * 0.026, 44);
  const room = phone ? 4 : clamp(1, Math.floor((width - 195 + gap) / (190 + gap)), 5);
  const portraits = rides.slice(0, room).filter((ride) => ride.route.length).map((ride) => {
    const mark = marks[rides.indexOf(ride)].node;
    const node = html(
      "div",
      { class: "portrait" },
      portrait(ride.route, phone ? 150 : 190, phone ? 130 : 190),
      html("b", {}, `${tenth(ride.distance)} ${unit.distance}`),
      html("span", {}, ride.title),
      html("span", {}, `${longDate(ride.day)}, ${whole(ride.climb ?? 0)} ${unit.elevation} up`),
    );
    node.addEventListener("pointerenter", () => mark.classList.add("on"));
    node.addEventListener("pointerleave", () => mark.classList.remove("on"));
    return node;
  });
  $("#cycling .portraits").replaceChildren(...portraits);
}

// --- Tours: a stage map tied to one long elevation profile -----------------------

function drawTours() {
  const [main, ...others] = data.tours;
  const section = $("#tours");
  const map = html("div", { class: "tour-map" });
  const size = html("p", { class: "tour-size" }, html("span", { class: "huge" }), html("span", { class: "unit" }, unit.distanceWord));
  const table = html("table", { class: "stages" });
  const profile = html("div", { class: "chart" });
  section.replaceChildren(
    html("h2", { class: "banner" }, main.title),
    html("div", { class: "tour" }, html("div", {}, size, html("p", { class: "lede" }, main.text), table), map),
    html("figure", {}, html("figcaption", {}, "Elevation from start to finish"), profile),
    html("div", { class: "tour-others" }),
  );
  setHuge(size, whole(main.distance));
  fitBanner($(".banner", section));

  const parts = [];
  const light = (stage) => {
    section.classList.toggle("focused", stage !== null);
    for (const part of parts) part.node.classList.toggle("on", part.stage === stage);
  };
  const track = (stage, node) => {
    parts.push({ stage, node });
    return node;
  };

  table.append(
    html("thead", {}, html("tr", {}, html("th", { colspan: 2 }, "Day"), html("th", {}, unit.distance), html("th", {}, unit.elevation))),
    html(
      "tbody",
      {},
      ...main.stages.map((stage, i) => {
        const where = stage.from === stage.to ? stage.from : [stage.from, stage.to].filter(Boolean).join(" to ");
        const row = track(i, html("tr", {}, html("th", { scope: "row" }, String(i + 1)), html("td", {}, where ?? ""), html("td", {}, whole(stage.distance)), html("td", {}, whole(stage.climb))));
        row.addEventListener("pointerenter", () => light(i));
        row.addEventListener("pointerleave", () => light(null));
        return row;
      }),
    ),
  );

  const phone = section.clientWidth < 700;
  const locate = drawTourMap(map, main, { height: phone ? 360 : 660, names: true, light, track });
  drawProfile(profile, main, { height: phone ? 180 : 280, light, track, locate });

  $(".tour-others", section).append(
    ...others.map((tour) => {
      const [smallMap, smallProfile] = [html("div", { class: "small-map" }), html("div", { class: "small-profile" })];
      return html("article", {}, html("h3", {}, tour.title), html("p", {}, tour.text), html("div", { class: "small-pair" }, smallMap, smallProfile));
    }),
  );
  section.querySelectorAll(".tour-others article").forEach((article, i) => {
    const still = { light: () => {}, track: (_, node) => node };
    const find = drawTourMap($(".small-map", article), others[i], { height: 190, names: false, ...still });
    drawProfile($(".small-profile", article), others[i], { height: 190, locate: find, compact: true, ...still });
  });
}

/** Scale one line of text to span its container, up to a sensible height. */
function fitBanner(banner) {
  banner.style.fontSize = "100px";
  banner.style.fontSize = `${clamp(44, (100 * banner.clientWidth) / wordsWidth(banner) - 0.5, 460)}px`;
}

/** Return a function that puts each place name where it hides the least of the map. */
function nameFinder(points, stops, width, height) {
  const road = points.flatMap((leg) =>
    leg.slice(1).flatMap(([x, y], i) => {
      const [fromX, fromY] = leg[i];
      const pieces = Math.ceil(Math.hypot(x - fromX, y - fromY) / 5);
      return Array.from({ length: pieces }, (_, n) => [fromX + ((x - fromX) * n) / pieces, fromY + ((y - fromY) * n) / pieces]);
    }),
  );
  const taken = stops.map(([x, y]) => ({ left: x - 15, right: x + 15, top: y - 15, bottom: y + 15 }));
  const apart = (a, b) => a.right < b.left || a.left > b.right || a.bottom < b.top || a.top > b.bottom;
  return (x, y, name) => {
    const [wide, high] = [name.length * 7, 22];
    const options = Array.from({ length: 16 }, (_, n) => {
      const angle = (n / 16) * 2 * Math.PI;
      const spot = { x: x + Math.cos(angle) * (20 + wide / 2), y: y + Math.sin(angle) * 27 };
      const box = { left: spot.x - wide / 2, right: spot.x + wide / 2, top: spot.y - high / 2, bottom: spot.y + high / 2 };
      const covered = road.filter(([px, py]) => px > box.left - 6 && px < box.right + 6 && py > box.top - 6 && py < box.bottom + 6).length;
      const clashes = taken.filter((other) => !apart(box, other)).length;
      const outside = box.left < 0 || box.right > width || box.top < 0 || box.bottom > height;
      return { ...spot, box, fits: !clashes && !outside, cost: covered - Math.abs(Math.cos(angle)) };
    });
    const fitting = options.filter(({ fits }) => fits);
    if (!fitting.length) return null;
    const best = fitting.reduce((a, b) => (b.cost < a.cost ? b : a));
    taken.push(best.box);
    return best;
  };
}

/** Draw a tour's route and return a function that moves a marker along it. */
function drawTourMap(box, tour, { height, names, light, track }) {
  const width = box.clientWidth;
  const legs = tour.stages.map((stage) => stage.rides.flatMap((ride) => activities[ride].route));
  if (legs.some((leg) => !leg.length)) {
    box.remove(); // Older imports can lack GPS. The table and profile still tell the story.
    return () => {};
  }
  const side = names ? Math.min(110, width * 0.2) : 16;
  const project = projector(boundsOf(legs.flat()), { x: side, y: names ? 44 : 16, width: width - side * 2, height: height - (names ? 88 : 32) });
  const picture = canvasOf(width, height, `Map of ${tour.title}`);

  const layers = ["halo", "road", "line"].map((name) =>
    legs.map((leg, i) => track(i, svg("path", { class: name, d: routePath(leg, project) }))),
  );
  for (const layer of layers) picture.append(...layer);

  const points = legs.map((leg) => leg.flat().map(project));
  const stops = [...points.map((leg) => leg[0]), points.at(-1).at(-1)];
  const nameSpot = names ? nameFinder(points, stops, width, height) : null;
  const marks = [];
  stops.forEach(([x, y], i) => {
    const stage = tour.stages[i];
    const place = stage ? stage.from : tour.stages.at(-1).to;
    if (!names) {
      if (i === 0 || !stage) picture.append(svg("circle", { class: "stop", cx: x, cy: y, r: 5 }));
      return;
    }
    if (place && place !== tour.stages[i - 1]?.from) {
      const spot = nameSpot(x, y, place); // The table still lists any place that does not fit.
      if (spot) picture.append(svg("text", { class: "stop-name", x: spot.x, y: spot.y + 5, "text-anchor": "middle" }, place));
    }
    if (!stage) return picture.append(svg("circle", { class: "stop finish", cx: x, cy: y, r: 8 }));
    const node = track(i, svg("g", {}, svg("circle", { class: "stop hit", cx: x, cy: y, r: 13 }), svg("text", { class: "stop-number", x, y: y + 5, "text-anchor": "middle" }, String(i + 1))));
    marks.push({
      node,
      about: () => ({
        title: `Day ${i + 1}, ${longDate(dayOf(stage.date))}`,
        rows: [
          ["From", stage.from ?? "Unknown"],
          ["Distance", `${tenth(stage.distance)} ${unit.distance}`],
          ["Climbing", `${whole(stage.climb)} ${unit.elevation}`],
          ["Time", clock(stage.hours)],
        ],
      }),
    });
  });
  picture.append(...marks.map(({ node }) => node));
  const rider = svg("circle", { class: "rider", r: names ? 9 : 6, visibility: "hidden" });
  picture.append(rider);
  box.replaceChildren(picture);
  listen(marks, { onEnter: (_, i) => light(i), onLeave: () => light(null) });

  const lengths = points.map((leg) => {
    let total = 0;
    return leg.map(([x, y], i) => (total += i ? Math.hypot(x - leg[i - 1][0], y - leg[i - 1][1]) : 0));
  });
  return (stage, share) => {
    rider.setAttribute("visibility", stage === null ? "hidden" : "visible");
    if (stage === null) return;
    const target = lengths[stage].at(-1) * share;
    const [x, y] = points[stage][Math.max(0, lengths[stage].findIndex((length) => length >= target))];
    rider.setAttribute("cx", x);
    rider.setAttribute("cy", y);
  };
}

function drawProfile(box, tour, { height, light, track, locate, compact = false }) {
  const heights = tour.profile;
  if (!heights.length) return (box.closest("figure") ?? box).remove();
  const width = box.clientWidth;
  const base = height - (compact ? 2 : 30);
  const highest = Math.max(...heights);
  const x = (i) => (i / (heights.length - 1)) * width;
  const y = (climb) => base - (Math.max(0, climb) / highest) * (base - (compact ? 26 : 58));
  const picture = canvasOf(width, height, `Elevation along ${tour.title}`);
  picture.append(svg("rect", { class: "sky", width, height: base }));

  // Split the profile by day, so a day can light up on the map and here together.
  let reached = 0;
  const edges = [0, ...tour.stages.map((stage) => (reached += stage.distance))].map((distance) =>
    clamp(0, Math.round(distance / tour.step), heights.length - 1),
  );
  tour.stages.forEach((_, i) => {
    const outline = [];
    for (let n = edges[i]; n <= edges[i + 1]; n++) outline.push([x(n), y(heights[n])]);
    if (outline.length < 2) return;
    const [from, to] = [outline[0][0], outline.at(-1)[0]];
    picture.append(
      track(i, svg("path", { class: "ground-fill", d: `${linePath(outline)}L${to},${base}L${from},${base}Z` })),
      track(i, svg("path", { class: "ridge", d: linePath(outline) })),
    );
    if (compact) return;
    if (i) picture.append(svg("line", { class: "divide", x1: from, x2: from, y1: 0, y2: base }));
    picture.append(track(i, svg("text", { class: "day-number", x: from + 7, y: 16 }, String(i + 1))));
  });

  const peak = heights.indexOf(highest);
  const flip = x(peak) > width - 90;
  picture.append(
    svg("text", { class: "peak", x: x(peak) + (flip ? -8 : 8), y: y(highest) - (compact ? 6 : 8), "text-anchor": flip ? "end" : "start" }, `${whole(highest)} ${unit.elevation}`),
  );
  if (!compact) {
    const step = tour.distance > 400 ? 100 : 50;
    for (let distance = step; distance < tour.distance - step / 4; distance += step) {
      picture.append(svg("text", { class: "axis", x: x(distance / tour.step), y: height - 8, "text-anchor": "middle" }, width < 700 && distance % (step * 2) ? "" : whole(distance)));
    }
    picture.append(svg("text", { class: "axis", x: 0, y: height - 8 }, unit.distanceWord));
  }

  const cursor = svg("line", { class: "cursor", y2: base, visibility: "hidden" });
  const reader = svg(
    "g",
    { class: "mark", tabindex: 0, role: "img", "aria-label": `Elevation along ${tour.title}. Use the left and right arrow keys.` },
    svg("rect", { class: "hit", width, height: base }),
  );
  picture.append(cursor, reader);
  let at = 0;
  const read = (next) => {
    at = clamp(0, next, heights.length - 1);
    const stage = Math.max(0, edges.findIndex((edge) => edge > at) - 1);
    const inStage = edges.findIndex((edge) => edge > at) < 0 ? tour.stages.length - 1 : stage;
    cursor.setAttribute("x1", x(at));
    cursor.setAttribute("x2", x(at));
    cursor.setAttribute("visibility", "visible");
    light(inStage);
    locate(inStage, (at - edges[inStage]) / Math.max(1, edges[inStage + 1] - edges[inStage]));
    const corner = picture.getBoundingClientRect();
    showTip({ x: corner.left + x(at), y: corner.top + 14 }, {
      title: `Day ${inStage + 1}`,
      rows: [
        [unit.distance === "mi" ? "Mile" : "Kilometer", whole(at * tour.step)],
        ["Elevation", `${whole(heights[at])} ${unit.elevation}`],
      ],
    });
  };
  const leave = () => {
    cursor.setAttribute("visibility", "hidden");
    light(null);
    locate(null);
    hideTip();
  };
  const follow = (event) =>
    read(Math.round(((event.clientX - picture.getBoundingClientRect().left) / width) * (heights.length - 1)));
  reader.addEventListener("pointermove", follow);
  reader.addEventListener("click", follow);
  reader.addEventListener("pointerleave", leave);
  reader.addEventListener("blur", leave);
  reader.addEventListener("keydown", (event) => {
    const move = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (!move) return;
    event.preventDefault();
    read(at + move * Math.ceil(heights.length / 60));
  });
  box.replaceChildren(picture);
}
