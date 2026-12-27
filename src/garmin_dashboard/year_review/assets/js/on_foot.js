// --- Running: one bar per run, built from whole miles -----------------------------

function drawRuns() {
  const runs = inSport("running").filter((run) => run.distance);
  const box = $("#running .runs");
  const width = box.clientWidth;
  const phone = width < 700;
  const height = phone ? 250 : 420;
  const [top, base] = [26, height - 34];
  const pitch = width / Math.max(runs.length, 14);
  const thick = pitch * (pitch > 14 ? 0.8 : 0.7);
  const longest = Math.max(...runs.map((run) => run.distance));
  const y = (distance) => base - (distance / longest) * (base - top);
  const picture = canvasOf(width, height, "Every run in date order");

  // The slowest few share one shade, so a single hilly trail run cannot flatten the rest.
  const paces = runs.map((run) => run.pace).sort((a, b) => a - b);
  const [fast, slow] = [paces[0], paces[Math.floor((paces.length - 1) * 0.94)]];
  const shade = (pace) => Math.round(clamp(0, (slow - pace) / Math.max(1, slow - fast), 1) * 100);

  const bars = svg("g", { class: "bars" });
  const marks = runs.map((run, i) => {
    const x = i * pitch;
    const bar = svg("g", { style: `--light: ${shade(run.pace)}%` }, svg("rect", { class: "bar-fill", x, y: y(run.distance), width: thick, height: base - y(run.distance) }));
    for (let mile = 1; mile < run.distance; mile++) {
      bar.append(svg("line", { class: "seam", x1: x - 1, x2: x + thick + 1, y1: y(mile), y2: y(mile) }));
    }
    bars.append(bar);
    if (!phone && pitch > 28) {
      picture.append(svg("text", { class: "bar-label", x: x + thick / 2, y: y(run.distance) - 8, "text-anchor": "middle" }, tenth(run.distance)));
    }
    return { about: () => describe(run), node: svg("g", {}, svg("rect", { class: "hit", x: x - (pitch - thick) / 2, width: pitch, height: base })) };
  });
  picture.append(bars, ...marks.map(({ node }) => node));

  let first = 0;
  const monthOf = (run) => new Date(NEW_YEAR + run.day * DAY_MS).getUTCMonth();
  runs.forEach((run, i) => {
    if (i + 1 < runs.length && monthOf(runs[i + 1]) === monthOf(run)) return;
    const name = monthName(run.day);
    picture.append(
      svg("line", { class: "span", x1: first * pitch, x2: i * pitch + thick, y1: base + 9, y2: base + 9 }),
      svg("text", { x: first * pitch, y: base + 28 }, phone ? name.slice(0, 1) : name),
    );
    first = i + 1;
  });
  box.replaceChildren(picture);
  listen(marks);

  $("#running figcaption").replaceChildren(
    `Every run in date order. Each block is a ${unit.distance === "mi" ? "mile" : "kilometer"}, and lighter is faster.`,
    html("span", { class: "ramp" }, html("span", {}, paceText(slow)), html("i"), html("span", {}, `${paceText(fast)} ${unit.pace}`)),
  );
}

/** Overlay a sport's local routes at one scale, as line art for its band. */
function drawArt(section, sport) {
  const routes = inSport(sport).map(({ route }) => route).filter((route) => route.length);
  const box = $(".art", section);
  if (!routes.length || !box.clientWidth) return box.replaceChildren();
  const near = (home) => routes.filter((route) => metersBetween(route[0][0], home) < 8000);
  const local = routes.map((route) => near(route[0][0])).sort((a, b) => b.length - a.length)[0];
  const [width, height] = [box.clientWidth, box.clientHeight];
  const project = projector(boundsOf(local.flat()), { x: 6, y: 6, width: width - 12, height: height - 12 });
  const frame = svg("svg", { width, height, viewBox: `0 0 ${width} ${height}`, "aria-hidden": "true" });
  const paths = local.map((route) => routePath(route, project));
  frame.append(svg("path", { class: "halo", d: paths.join("") }), ...paths.map((d) => svg("path", { class: "line", d })));
  box.replaceChildren(frame);
}

// --- Hiking: the year's profiles as one mountain range -----------------------------

function drawHikes() {
  const box = $("#hiking .range");
  const { step, profiles } = data.hikes;
  if (!profiles.length) return box.parentElement.remove();

  // An overnight trip is one mountain, so its days share a lowest point.
  const trips = [];
  for (const { activity, heights, joins } of profiles) {
    const item = { hike: activities[activity], heights, joins, length: (heights.length - 1) * step };
    if (joins) trips.at(-1).push(item);
    else trips.push([item]);
  }
  const hikes = trips.flatMap((trip) => {
    const all = trip.flatMap(({ heights }) => heights);
    const low = Math.min(...all);
    return trip.map((item) => {
      const rises = item.heights.map((height) => height - low);
      return { ...item, rises, rise: Math.max(...rises), tallness: Math.max(...all) - low };
    });
  });
  const highest = Math.max(...hikes.map(({ rise }) => rise));
  const width = box.clientWidth;
  if (width < 700) return stackHikes(box, hikes, highest, step);

  // Neighbors overlap a little, like ridges. They all share one scale.
  const overlap = 0.16;
  let reach = 0;
  hikes.forEach((item, i) => {
    if (i && !item.joins) reach -= Math.min(item.length, hikes[i - 1].length) * overlap;
    item.from = reach;
    reach += item.length;
  });
  const margin = 24;
  const across = (width - margin * 3) / reach;
  const [labels, range] = [186, clamp(280, width * 0.3, 480)];
  const height = labels + range;
  for (const item of hikes) {
    item.outline = item.rises.map((rise, n) => [margin + (item.from + n * step) * across, height - (rise / highest) * range]);
    item.peak = item.outline[item.rises.indexOf(item.rise)];
  }
  const picture = canvasOf(width, height, "Elevation of every hike, side by side");
  picture.append(...hangFlags(hikes, width, labels));

  const marks = [];
  const depth = [...hikes].sort((a, b) => b.tallness - a.tallness);
  const tones = [...new Set(depth.map(({ tallness }) => tallness))];
  depth.forEach((item) => {
    const [first, last] = [item.outline[0], item.outline.at(-1)];
    const next = hikes[hikes.indexOf(item) + 1];
    // The slopes outside the outline only finish the mountain. The rim is the real path.
    const footBefore = item.joins ? 0 : (height - first[1]) * 0.45;
    const footAfter = next?.joins ? 0 : (height - last[1]) * 0.45;
    const node = svg(
      "g",
      { style: `--near: ${Math.round((tones.indexOf(item.tallness) / Math.max(1, tones.length - 1)) * 100)}%` },
      svg("path", { class: "mountain", d: `${linePath(item.outline)}L${last[0] + footAfter},${height + 1}L${first[0] - footBefore},${height + 1}Z` }),
      svg("path", { class: "rim", d: linePath(item.outline) }),
    );
    picture.append(node);
    marks.push({ item, node, about: () => describe(item.hike) });
  });
  box.replaceChildren(picture);
  listen(marks.sort((a, b) => a.item.from - b.item.from));
}

/** Name every summit like a panorama board, on poles that never cross another name. */
function hangFlags(hikes, width, space) {
  const LEVELS = 4;
  const flags = hikes.map(({ hike, peak: [pole, top] }) => {
    const name = hike.place ?? hike.title;
    const size = `${shortDate(hike.day)}, ${tenth(hike.distance)} ${unit.distance}`;
    return { pole, top, name, size, wide: Math.max(name.length * 7.4, size.length * 6.6) + 14 };
  });
  const crosses = (x, { left, right }) => x > left + 1 && x < right - 1;
  const clash = (a, b) =>
    a.level === b.level ? a.left < b.right && b.left < a.right : a.level > b.level ? crosses(a.pole, b) : crosses(b.pole, a);

  // Try spots from the top down and back up whenever a later name has nowhere to go.
  let tries = 5000;
  const arrange = (placed) => {
    const flag = flags[placed.length];
    if (!flag) return placed;
    for (const side of [1, -1]) {
      const [left, right] = side > 0 ? [flag.pole, flag.pole + flag.wide] : [flag.pole - flag.wide, flag.pole];
      if (left < 0 || right > width) continue;
      for (let level = LEVELS - 1; level >= 0; level--) {
        const spot = { pole: flag.pole, left, right, level, side };
        if (--tries < 0) return null;
        if (placed.some((other) => clash(spot, other))) continue;
        const rest = arrange([...placed, spot]);
        if (rest) return rest;
      }
    }
    return null;
  };
  const spots = arrange([]) ?? tallestFlags(flags, width, LEVELS, clash);

  return flags.flatMap(({ pole, top, name, size }, i) => {
    if (!spots[i]) return [];
    const y = space - 34 - spots[i].level * 44;
    const text = { x: pole + spots[i].side * 8, "text-anchor": spots[i].side > 0 ? "start" : "end" };
    return [
      svg("line", { class: "pole", x1: pole, x2: pole, y1: y - 13, y2: top - 4 }),
      svg("text", { class: "flag-name", ...text, y }, name),
      svg("text", { class: "flag-size", ...text, y: y + 17 }, size),
    ];
  });
}

/** In a crowded year, name the tallest climbs first and leave the rest to their tooltips. */
function tallestFlags(flags, width, levels, clash) {
  const spots = flags.map(() => null);
  const byHeight = flags.map((_, i) => i).sort((a, b) => flags[a].top - flags[b].top);
  for (const i of byHeight) {
    const { pole, wide } = flags[i];
    const options = [1, -1].flatMap((side) =>
      Array.from({ length: levels }, (_, n) => ({
        pole,
        side,
        level: levels - 1 - n,
        left: side > 0 ? pole : pole - wide,
        right: side > 0 ? pole + wide : pole,
      })),
    );
    spots[i] = options.find((spot) => spot.left >= 0 && spot.right <= width && !spots.some((other) => other && clash(spot, other))) ?? null;
  }
  return spots;
}

/** On phones, stack the same profiles, still at one shared scale. */
function stackHikes(box, hikes, highest, step) {
  const width = box.clientWidth;
  const longest = Math.max(...hikes.map(({ length }) => length));
  let base = 0;
  const rows = hikes.map(({ hike, rises, rise }) => {
    const y = (climb) => base - (climb / highest) * 96;
    base += (rise / highest) * 96 + 44;
    const outline = rises.map((climb, n) => [((n * step) / longest) * width, y(climb)]);
    return { hike, base, outline };
  });
  const picture = canvasOf(width, base + 34, "Elevation of every hike");
  const marks = rows.map(({ hike, base: floor, outline }, i) => ({
    about: () => describe(hike),
    node: svg(
      "g",
      { style: `--near: ${Math.round((i / hikes.length) * 100)}%` },
      svg("path", { class: "mountain", d: `${linePath(outline)}L${outline.at(-1)[0]},${floor}L0,${floor}Z` }),
      svg("path", { class: "rim", d: linePath(outline) }),
      svg("text", { class: "flag-name", y: floor + 19 }, hike.place ?? hike.title),
      svg("text", { class: "flag-size", x: width, y: floor + 19, "text-anchor": "end" }, `${shortDate(hike.day)}, ${tenth(hike.distance)} ${unit.distance}`),
    ),
  }));
  picture.append(...marks.map(({ node }) => node));
  box.replaceChildren(picture);
  listen(marks);
}

// --- Walking: every route at one scale, set in rows like handwriting -----------------

function drawWalks() {
  const walks = inSport("walking").filter((walk) => walk.route.length);
  const section = $("#walking");
  const box = $(".wall", section);
  if (!walks.length) return box.parentElement.remove();
  box.style.marginTop = "";
  const width = box.clientWidth;
  const phone = width < 1000;
  const head = $(".head", section).getBoundingClientRect();
  const lead = phone ? 0 : box.getBoundingClientRect().top - head.top;
  const reserved = phone ? 0 : Math.max($(".head", section).scrollWidth, head.width) + 56;
  box.style.marginTop = `${-lead}px`;

  const scale = phone ? 0.05 : 0.076; // Pixels per meter.
  const glyphs = walks.map((walk) => {
    const bounds = boundsOf(walk.route);
    const squeeze = Math.cos(radians(bounds.south));
    const size = {
      width: Math.max(8, (bounds.east - bounds.west) * squeeze * METERS_PER_DEGREE * scale),
      height: Math.max(8, (bounds.north - bounds.south) * METERS_PER_DEGREE * scale),
    };
    return { walk, bounds, ...size };
  });

  // Fill rows in date order. Rows beside the heading are shorter.
  const [gap, leading] = phone ? [14, 20] : [26, 30];
  const rows = [];
  let y = 0;
  let queue = [...glyphs];
  while (queue.length) {
    const left = y < lead ? reserved : 0;
    const row = [];
    let used = 0;
    while (queue.length && (!row.length || used + gap + queue[0].width <= width - left)) {
      used += (row.length ? gap : 0) + queue[0].width;
      row.push(queue.shift());
    }
    const tallest = Math.max(...row.map(({ height }) => height));
    const spare = queue.length && row.length > 1 ? (width - left - used) / (row.length - 1) : 0;
    let x = left;
    for (const glyph of row) {
      Object.assign(glyph, { x, y: y + tallest - glyph.height });
      x += glyph.width + gap + spare;
    }
    rows.push(row);
    y += tallest + leading;
  }
  const height = Math.max(y, lead);
  const picture = canvasOf(width, height, "Every walk, drawn at the same scale");
  const marks = glyphs.map(({ walk, bounds, ...at }) => {
    const d = routePath(walk.route, projector(bounds, at));
    return {
      about: () => describe(walk),
      node: svg(
        "g",
        {},
        svg("path", { class: "halo", d }),
        svg("path", { class: "line", d }),
        svg("rect", { class: "hit", x: at.x - 8, y: at.y - 8, width: at.width + 16, height: at.height + 16 }),
      ),
    };
  });
  picture.append(...marks.map(({ node }) => node));
  box.replaceChildren(picture);
  listen(marks);
}
